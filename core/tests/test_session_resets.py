"""The boundary rule restarts a session at a successful boundary
(docs/adr/0119), against Postgres.

Each test pins one refusal the design was shaped against, and one the
happy path: no reset without a handoff written on the server by the
session's own worker after the boundary; none after a failure; none
outside a project its person authorized, or in arm A, checked when the
decision is made; only a person authorizes; one successor per reset, for
the turn the reset was decided at, refused once the session went on or the
project was revoked; and the successor takes back the task the old session
held.

The hooks are one ``mcp_token`` subject (the CLI's), the agent inside the
session another (its MCP token), the person on the web ``human_api`` with
no subject: what the server sees of each.

Each guard below was observed failing (pytest exit 1) against the mutation
of ``services/session_resets.py`` named beside it as ``Mutation:``, applied
alone, on 2026-12-12 on branch reset-boundary, and passing once it was
reverted.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import select, update
from tests_helpers import handoff_if_owed

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ForbiddenError, NotFoundError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_session import AgentSession, Attention, SessionReporter
from mycelium_core.models.agent_session_reset import AgentSessionBoundary
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import agent_sessions as sessions_svc
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import note_parts as parts_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import session_resets as svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.auth import signup

CC = "claude_code"
PROJECT = "humus"
#: The turn the tests decide at: Claude Code's ``prompt_id`` of its ``Stop``.
PROMPT = "6f1c2b9e-0d4a-4c51-9a3e-1b2c3d4e5f60"


@pytest.fixture
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(s, email=_email(), password="pw-strong-123", org_name="RST")
    return r.org_id, r.user_id


def _person(org: uuid.UUID, user: uuid.UUID):  # type: ignore[no-untyped-def]  # an async context manager factory, typed by tenant_session
    return tenant_session(str(org), str(user), actor_kind="human_api")


def _token(org: uuid.UUID, user: uuid.UUID, token: str):  # type: ignore[no-untyped-def]  # as above
    return tenant_session(str(org), str(user), actor_kind="mcp_token", actor_subject_id=token)


def _agent(org: uuid.UUID, user: uuid.UUID, token: str, worker_id: uuid.UUID):  # type: ignore[no-untyped-def]  # as above
    return tenant_session(
        str(org), str(user), actor_kind="mcp_token", actor_subject_id=token, worker_id=worker_id
    )


async def _authorize(org: uuid.UUID, user: uuid.UUID, project: str = PROJECT) -> None:
    async with _person(org, user) as s:
        await svc.authorize(s, org_id=org, actor_id=user, project=project)


async def _open(
    org: uuid.UUID,
    user: uuid.UUID,
    hooks: str,
    *,
    project: str = PROJECT,
    succeeds: uuid.UUID | None = None,
    prompt: str | None = None,
    reported_by: SessionReporter = SessionReporter.HOOKS,
) -> tuple[uuid.UUID, str, svc.Resume | None]:
    async with _token(org, user, hooks) as s:
        row, key, resume = await svc.open_session(
            s,
            org_id=org,
            actor_id=user,
            agent=CC,
            host_ref=uuid.uuid4().hex,
            project=project,
            machine="lab",
            accepts_messages=True,
            succeeds=succeeds,
            reported_by=reported_by,
            succeeds_prompt=(prompt or PROMPT) if succeeds else None,
        )
        return row.id, key, resume


async def _set_arm(org: uuid.UUID, user: uuid.UUID, sid: uuid.UUID, arm: str | None) -> None:
    """Test setup: the arm is drawn at random by the server, so a test that
    needs one arm writes it, as the draw would have."""
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(update(AgentSession).where(AgentSession.id == sid).values(reset_arm=arm))


async def _prompt(org: uuid.UUID, user: uuid.UUID, hooks: str, sid: uuid.UUID) -> None:
    async with _token(org, user, hooks) as s:
        await sessions_svc.report(
            s,
            org_id=org,
            actor_id=user,
            session_id=sid,
            attention=Attention.WORKING,
            prompt=f"prompt {uuid.uuid4().hex[:6]}",
            turn=str(uuid.uuid4()),
        )


async def _decide(
    org: uuid.UUID,
    user: uuid.UUID,
    hooks: str,
    sid: uuid.UUID,
    *,
    prompt: str = PROMPT,
    head_moved: bool = True,
    failed: bool = False,
    turn_started: dt.datetime | None = None,
) -> svc.Decision:
    async with _token(org, user, hooks) as s:
        return await svc.decide(
            s,
            org_id=org,
            actor_id=user,
            session_id=sid,
            prompt_id=prompt,
            head_moved=head_moved,
            failed=failed,
            turn_started=turn_started,
        )


async def _redeem(
    r: _Ready, token: str | None, *, prompt: str = PROMPT, hooks: str | None = None
) -> svc.Redeemed:
    async with _token(r.org, r.user, hooks or r.hooks) as s:
        return await svc.redeem(
            s,
            org_id=r.org,
            actor_id=r.user,
            session_id=r.sid,
            prompt_id=prompt,
            token=token or "",
        )


async def _worker(org: uuid.UUID, user: uuid.UUID, agent: str, key: str) -> uuid.UUID:
    async with _token(org, user, agent) as s:
        w = await workers_svc.open_worker(s, org_id=org, actor_id=user, label="cc", join_key=key)
        return w.id


async def _held_task(org: uuid.UUID, user: uuid.UUID, agent: str, worker: uuid.UUID) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="Fix the sweep")
        task_id = task.id
    async with _agent(org, user, agent, worker) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task_id, worker_id=worker)
    return task_id


async def _write_handoff(
    org: uuid.UUID, user: uuid.UUID, agent: str, worker: uuid.UUID, task_id: uuid.UUID
) -> uuid.UUID:
    """The session's agent writes its handoff into the task's work note,
    naming its worker as every write by a model does (docs/adr/0115)."""
    async with _agent(org, user, agent, worker) as s:
        note = await notes_svc.get_or_create_work_note(
            s, org_id=org, actor_id=user, task_id=task_id
        )
        await parts_svc.create_part(
            s,
            org_id=org,
            actor_id=user,
            note_id=note.id,
            body="Handoff: committed the fix; next, merge into 7.0. Question: merge now?",
        )
        return note.id


async def _resets(org: uuid.UUID, user: uuid.UUID, sid: uuid.UUID) -> list[str | None]:
    """The turns at whose end a reset of ``sid`` was decided."""
    async with tenant_session(str(org), str(user)) as s:
        return list(
            (
                await s.execute(
                    select(AgentSessionBoundary.prompt_id).where(
                        AgentSessionBoundary.session_id == sid,
                        AgentSessionBoundary.ended == "reset",
                    )
                )
            )
            .scalars()
            .all()
        )


async def _closed_and_held(
    org: uuid.UUID, user: uuid.UUID, sid: uuid.UUID, task: uuid.UUID
) -> tuple[bool, bool]:
    """Whether ``sid`` is closed, and whether ``task`` is still held."""
    async with tenant_session(str(org), str(user)) as s:
        row = (await s.execute(select(AgentSession).where(AgentSession.id == sid))).scalar_one()
        held = (
            await s.execute(
                select(TaskLease.id).where(
                    TaskLease.task_id == task, TaskLease.released_at.is_(None)
                )
            )
        ).first()
    return row.closed_at is not None, held is not None


class _Ready:
    """A session in arm B of an authorized project, whose agent holds a task
    and has just ended a turn at a boundary."""

    org: uuid.UUID
    user: uuid.UUID
    hooks: str
    agent: str
    sid: uuid.UUID
    worker: uuid.UUID
    task: uuid.UUID


async def _ready(*, authorize: bool = True, arm: str | None = "B") -> _Ready:
    r = _Ready()
    r.org, r.user = await _org()
    if authorize:
        await _authorize(r.org, r.user)
    r.hooks, r.agent = str(uuid.uuid4()), str(uuid.uuid4())
    r.sid, key, _ = await _open(r.org, r.user, r.hooks)
    await _set_arm(r.org, r.user, r.sid, arm)
    r.worker = await _worker(r.org, r.user, r.agent, key)
    r.task = await _held_task(r.org, r.user, r.agent, r.worker)
    await _prompt(r.org, r.user, r.hooks, r.sid)
    return r


async def _reset(r: _Ready, *, turn_started: dt.datetime | None = None) -> svc.Decision:
    """The boundary, the handoff, and the reset decided at the turn's end."""
    assert (await _decide(r.org, r.user, r.hooks, r.sid)).action == "write_handoff"
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    decided = await _decide(r.org, r.user, r.hooks, r.sid, turn_started=turn_started)
    assert decided.action == "reset"
    return decided


async def _stations(org: uuid.UUID, user: uuid.UUID) -> dict[str, uuid.UUID]:
    async with tenant_session(str(org), str(user)) as s:
        w = await wf_svc.create_workflow(
            s,
            org_id=org,
            actor_id=user,
            name=f"stations-{uuid.uuid4().hex[:8]}",
            states=[
                wf_svc.StateSpec(name="todo", ord=0, is_initial=True),
                wf_svc.StateSpec(name="in_progress", ord=1),
                wf_svc.StateSpec(name="verify", ord=2, checks_work=True),
                wf_svc.StateSpec(name="done", ord=3, is_terminal=True),
            ],
            transitions=[("todo", "in_progress"), ("in_progress", "verify"), ("verify", "done")],
        )
        await wf_svc.set_default_workflow(s, org_id=org, actor_id=user, workflow_id=w.id)
        return {
            r.name: r.id
            for r in (
                await s.execute(select(WorkflowState).where(WorkflowState.workflow_id == w.id))
            )
            .scalars()
            .all()
        }


async def _move(
    org: uuid.UUID,
    user: uuid.UUID,
    agent: str,
    worker: uuid.UUID,
    task_id: uuid.UUID,
    state: uuid.UUID,
) -> None:
    async with _agent(org, user, agent, worker) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task_id, worker_id=worker)
        t = await tasks_svc.get_task(s, org_id=org, task_id=task_id)
        await handoff_if_owed(
            s, org_id=org, actor_id=user, task_id=task_id, into_state_id=state, worker_id=worker
        )
        await tasks_svc.set_state(
            s,
            org_id=org,
            actor_id=user,
            task_id=task_id,
            expected_version=t.version,
            state_id=state,
            worker_id=worker,
        )


# --- who authorizes ---------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "subject"),
    [
        ("human_api", "token"),  # an agent token over REST, the CLI's included
        ("mcp_token", "token"),  # an agent token over MCP
        ("agent_run", "run"),
        ("human_telegram", None),
        ("system", None),
    ],
)
async def test_only_a_person_authorizes_a_project(kind: str, subject: str | None) -> None:
    """Mutation: ``_require_person`` in ``authorize`` replaced by the role
    check alone. All five cases failed: the call succeeded."""
    org, user = await _org()
    async with tenant_session(
        str(org),
        str(user),
        actor_kind=kind,
        actor_subject_id=str(uuid.uuid4()) if subject else None,
    ) as s:
        with pytest.raises(ForbiddenError) as e:
            await svc.authorize(s, org_id=org, actor_id=user, project=PROJECT)
    assert e.value.code is MessageCode.AGENT_PERSON_ONLY
    async with _person(org, user) as s:
        assert await svc.projects(s, org_id=org, actor_id=user) == []


async def test_authorize_and_revoke_are_the_persons_own_list() -> None:
    org, user = await _org()
    async with _person(org, user) as s:
        assert await svc.authorize(s, org_id=org, actor_id=user, project=" humus ") == ["humus"]
        assert await svc.authorize(s, org_id=org, actor_id=user, project="humus") == ["humus"]
        assert await svc.authorize(s, org_id=org, actor_id=user, project="mycelium") == [
            "humus",
            "mycelium",
        ]
        assert await svc.revoke(s, org_id=org, actor_id=user, project="humus") == ["mycelium"]
        with pytest.raises(UnprocessableError) as e:
            await svc.authorize(s, org_id=org, actor_id=user, project="  ")
    assert e.value.code is MessageCode.SESSION_RESET_PROJECT


# --- the arm ----------------------------------------------------------------


async def test_the_arm_is_drawn_only_in_an_authorized_project_and_kept() -> None:
    org, user = await _org()
    await _authorize(org, user)
    hooks = str(uuid.uuid4())
    arms: set[str | None] = set()
    for _ in range(24):
        sid, _, _ = await _open(org, user, hooks)
        async with tenant_session(str(org), str(user)) as s:
            arms.add(
                (
                    await s.execute(select(AgentSession.reset_arm).where(AgentSession.id == sid))
                ).scalar_one()
            )
    # Both arms appear in 24 draws unless the draw is broken (2 * 2^-24).
    assert arms == {"A", "B"}
    outside, _, _ = await _open(org, user, hooks, project="client-repo")
    async with tenant_session(str(org), str(user)) as s:
        row = (await s.execute(select(AgentSession).where(AgentSession.id == outside))).scalar_one()
        assert row.reset_arm is None
        ref = row.host_ref
    # A reopening keeps what the first opening decided, even once the project
    # is authorized: the arm is assigned at entry.
    await _authorize(org, user, "client-repo")
    async with _token(org, user, hooks) as s:
        again, _, _ = await svc.open_session(
            s, org_id=org, actor_id=user, agent=CC, host_ref=ref, project="client-repo"
        )
        assert again.id == outside
        assert again.reset_arm is None


# --- refusals ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("authorize", "arm", "reason"),
    [
        (True, None, "not_in_experiment"),
        (True, "A", "arm_a"),
        (False, "B", "not_authorized"),
    ],
)
async def test_no_instruction_and_no_reset_outside_arm_b_of_an_authorized_project(
    _embedder: None, authorize: bool, arm: str | None, reason: str
) -> None:
    """Mutation: the two arm checks removed from ``decide``; the arm-A and
    the no-arm cases failed. Mutation: the authorization check removed from
    ``decide``; the unauthorized case failed."""
    r = await _ready(authorize=authorize, arm=arm)
    first = await _decide(r.org, r.user, r.hooks, r.sid)
    assert (first.action, first.reason) == ("none", reason)
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    second = await _decide(r.org, r.user, r.hooks, r.sid)
    assert second.action == "none"
    assert await _resets(r.org, r.user, r.sid) == []


async def test_a_project_revoked_after_the_boundary_decides_no_reset(_embedder: None) -> None:
    """The authorization is read when the reset is decided, not only when
    the boundary opened.

    Mutation: the authorization check in ``decide`` moved after the open
    boundary is read, for a new boundary only."""
    r = await _ready()
    assert (await _decide(r.org, r.user, r.hooks, r.sid)).action == "write_handoff"
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    async with _person(r.org, r.user) as s:
        await svc.revoke(s, org_id=r.org, actor_id=r.user, project=PROJECT)
    decided = await _decide(r.org, r.user, r.hooks, r.sid)
    assert (decided.action, decided.reason) == ("none", "not_authorized")
    assert await _resets(r.org, r.user, r.sid) == []


async def test_a_revoked_project_accepts_no_successor(_embedder: None) -> None:
    """Revoked between the decision and the successor's start: the
    succession is refused, and nothing is closed by it.

    Mutation: the authorization check removed from ``open_session``."""
    r = await _ready()
    await _reset(r)
    async with _person(r.org, r.user) as s:
        await svc.revoke(s, org_id=r.org, actor_id=r.user, project=PROJECT)
    with pytest.raises(UnprocessableError) as e:
        await _open(r.org, r.user, r.hooks, succeeds=r.sid)
    assert e.value.code is MessageCode.SESSION_SUCCESSION_INVALID
    assert await _closed_and_held(r.org, r.user, r.sid, r.task) == (False, True)


async def test_no_reset_without_a_handoff(_embedder: None) -> None:
    """Mutation: ``handoff_written`` answers True without reading anything."""
    r = await _ready()
    first = await _decide(r.org, r.user, r.hooks, r.sid)
    assert (first.action, first.task_id, first.held) == ("write_handoff", r.task, True)
    second = await _decide(r.org, r.user, r.hooks, r.sid)
    assert (second.action, second.reason) == ("none", "no_handoff")
    assert await _resets(r.org, r.user, r.sid) == []


async def test_a_handoff_written_by_another_session_does_not_count(_embedder: None) -> None:
    """Mutation: in ``handoff_written``, the session's workers replaced by
    every worker of the workspace."""
    r = await _ready()
    await _decide(r.org, r.user, r.hooks, r.sid)
    other_hooks, other_agent = str(uuid.uuid4()), str(uuid.uuid4())
    _, other_key, _ = await _open(r.org, r.user, other_hooks)
    other_worker = await _worker(r.org, r.user, other_agent, other_key)
    await _write_handoff(r.org, r.user, other_agent, other_worker, r.task)
    second = await _decide(r.org, r.user, r.hooks, r.sid)
    assert (second.action, second.reason) == ("none", "no_handoff")
    assert await _resets(r.org, r.user, r.sid) == []


async def test_a_handoff_written_before_the_boundary_does_not_count(_embedder: None) -> None:
    """Mutation: in ``handoff_written``, the boundary's start replaced by the
    epoch."""
    r = await _ready()
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    first = await _decide(r.org, r.user, r.hooks, r.sid)
    assert first.action == "write_handoff"
    second = await _decide(r.org, r.user, r.hooks, r.sid)
    assert (second.action, second.reason) == ("none", "no_handoff")


async def test_no_reset_after_a_failure(_embedder: None) -> None:
    """Mutation: the failure branch of ``decide`` disabled (``if False:``)."""
    r = await _ready()
    failed = await _decide(r.org, r.user, r.hooks, r.sid, failed=True)
    assert (failed.action, failed.reason) == ("none", "failure")
    # A failure after the instruction ends the boundary too.
    await _prompt(r.org, r.user, r.hooks, r.sid)
    assert (await _decide(r.org, r.user, r.hooks, r.sid)).action == "write_handoff"
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    after = await _decide(r.org, r.user, r.hooks, r.sid, failed=True)
    assert (after.action, after.reason) == ("none", "failure")
    assert await _resets(r.org, r.user, r.sid) == []
    async with tenant_session(str(r.org), str(r.user)) as s:
        ends = (
            (
                await s.execute(
                    select(AgentSessionBoundary.ended).where(
                        AgentSessionBoundary.session_id == r.sid
                    )
                )
            )
            .scalars()
            .all()
        )
    assert ends == ["failed"]


async def test_no_boundary_without_head_moved_or_a_delivered_task(_embedder: None) -> None:
    r = await _ready()
    decided = await _decide(r.org, r.user, r.hooks, r.sid, head_moved=False)
    assert (decided.action, decided.reason) == ("none", "no_boundary")


async def test_a_turn_begun_after_the_boundary_lapses_it(_embedder: None) -> None:
    """The session, or its person, went on: the handoff asked for belongs to
    a boundary that no longer is one."""
    r = await _ready()
    await _decide(r.org, r.user, r.hooks, r.sid)
    await _prompt(r.org, r.user, r.hooks, r.sid)
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    decided = await _decide(r.org, r.user, r.hooks, r.sid, head_moved=False)
    assert (decided.action, decided.reason) == ("none", "no_boundary")
    assert await _resets(r.org, r.user, r.sid) == []


async def test_a_reset_the_session_went_on_from_closes_nothing_and_accepts_no_successor(
    _embedder: None,
) -> None:
    """The launcher did not type /clear (the person was typing, or the
    session stayed busy) and the session went on: the reset is not retried,
    the session stays open with its leases, and a successor claiming it
    later is refused.

    Mutation: the check of a turn begun after the reset removed from
    ``open_session``."""
    r = await _ready()
    await _reset(r)
    await _prompt(r.org, r.user, r.hooks, r.sid)
    assert await _closed_and_held(r.org, r.user, r.sid, r.task) == (False, True)
    with pytest.raises(UnprocessableError) as e:
        await _open(r.org, r.user, r.hooks, succeeds=r.sid)
    assert e.value.code is MessageCode.SESSION_SUCCESSION_INVALID
    assert await _closed_and_held(r.org, r.user, r.sid, r.task) == (False, True)


async def test_the_orchestrator_opens_no_successor(_embedder: None) -> None:
    """A successor is in arm B, whose rule acts through the host's hooks: a
    session the orchestrator reports has none (docs/adr/0121).

    Mutation: the reporter check removed from ``open_session``."""
    r = await _ready()
    await _reset(r)
    with pytest.raises(UnprocessableError) as e:
        await _open(
            r.org, r.user, r.hooks, succeeds=r.sid, reported_by=SessionReporter.ORCHESTRATOR
        )
    assert e.value.code is MessageCode.SESSION_SUCCESSION_INVALID
    assert await _closed_and_held(r.org, r.user, r.sid, r.task) == (False, True)


async def test_a_successor_names_the_turn_its_reset_was_decided_at(_embedder: None) -> None:
    """The order the launcher carried names a session and a turn; a
    successor naming another turn of that session is not its successor.

    Mutation: the prompt comparison removed from ``open_session``."""
    r = await _ready()
    await _reset(r)
    with pytest.raises(UnprocessableError) as e:
        await _open(r.org, r.user, r.hooks, succeeds=r.sid, prompt=str(uuid.uuid4()))
    assert e.value.code is MessageCode.SESSION_SUCCESSION_INVALID
    assert await _closed_and_held(r.org, r.user, r.sid, r.task) == (False, True)


async def test_a_task_delivered_in_the_turn_is_a_boundary_with_nothing_to_retake(
    _embedder: None,
) -> None:
    org, user = await _org()
    await _authorize(org, user)
    states = await _stations(org, user)
    hooks, agent = str(uuid.uuid4()), str(uuid.uuid4())
    sid, key, _ = await _open(org, user, hooks)
    await _set_arm(org, user, sid, "B")
    worker = await _worker(org, user, agent, key)
    task_id = await _held_task(org, user, agent, worker)
    await _prompt(org, user, hooks, sid)
    for state in ("in_progress", "verify"):
        await _move(org, user, agent, worker, task_id, states[state])
    decided = await _decide(org, user, hooks, sid, head_moved=False)
    assert (decided.action, decided.task_id, decided.held) == ("write_handoff", task_id, False)


# --- the happy path ---------------------------------------------------------


async def test_a_reset_closes_the_session_and_its_successor_takes_the_task_back(
    _embedder: None,
) -> None:
    """The server decides the reset at the end of the turn and records it
    against that turn; the new conversation the launcher's /clear started
    opens as its successor, which closes the previous session with its
    leases.

    Mutations: the check that the reset has no successor yet (``taken``)
    removed from ``open_session``; the reset row not written by ``decide``
    (the successor is refused)."""
    r = await _ready()
    asked = await _decide(r.org, r.user, r.hooks, r.sid)
    assert asked.action == "write_handoff"
    note_id = await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    decided = await _decide(r.org, r.user, r.hooks, r.sid)
    assert (decided.action, decided.task_id, decided.held) == ("reset", r.task, True)
    # Asked again for the same turn, the answer is the same and one reset
    # is recorded.
    assert (await _decide(r.org, r.user, r.hooks, r.sid)).action == "reset"
    assert await _resets(r.org, r.user, r.sid) == [PROMPT]
    # Deciding closes nothing: the launcher has not typed /clear yet.
    assert await _closed_and_held(r.org, r.user, r.sid, r.task) == (False, True)

    # The new conversation in the same process, after /clear.
    new_agent = str(uuid.uuid4())
    succ, succ_key, resume = await _open(r.org, r.user, r.hooks, succeeds=r.sid)
    assert resume is not None
    assert (resume.previous_session_id, resume.task_id, resume.retake, resume.note_id) == (
        r.sid,
        r.task,
        True,
        note_id,
    )
    # The close freed it, as a person's close does.
    assert await _closed_and_held(r.org, r.user, r.sid, r.task) == (True, False)

    async with tenant_session(str(r.org), str(r.user)) as s:
        arm = (
            await s.execute(select(AgentSession.reset_arm).where(AgentSession.id == succ))
        ).scalar_one()
    assert arm == "B"
    new_worker = await _worker(r.org, r.user, new_agent, succ_key)
    async with _agent(r.org, r.user, new_agent, new_worker) as s:
        lease = await leases_svc.acquire(
            s, org_id=r.org, actor_id=r.user, task_id=r.task, worker_id=new_worker
        )
    assert lease.holder_worker_id == new_worker

    # One successor per reset, and none for a session no reset ended.
    with pytest.raises(UnprocessableError) as e:
        await _open(r.org, r.user, r.hooks, succeeds=r.sid)
    assert e.value.code is MessageCode.SESSION_SUCCESSION_INVALID
    with pytest.raises(UnprocessableError) as e:
        await _open(r.org, r.user, r.hooks, succeeds=succ)
    assert e.value.code is MessageCode.SESSION_SUCCESSION_INVALID


async def test_a_successor_waits_for_a_prompt_until_its_first_turn(_embedder: None) -> None:
    """The sessions page shows a successor no prompt has reached: the
    launcher could not type its first one, so it waits for the person. Read
    from the turns, not from what the machine says.

    Observed failing before ``successor_waiting`` existed (no attribute)."""
    import datetime as dt

    r = await _ready()
    await _reset(r)
    succ, _key, _resume = await _open(r.org, r.user, r.hooks, succeeds=r.sid)

    async def waiting() -> dict[uuid.UUID | None, bool]:
        async with tenant_session(str(r.org), str(r.user)) as s:
            views = await sessions_svc.overview(
                s, org_id=r.org, actor_id=r.user, limit=50, now=dt.datetime.now(dt.UTC)
            )
        return {v.session_id: v.successor_waiting for v in views}

    before = await waiting()
    assert before[succ] is True
    await _prompt(r.org, r.user, r.hooks, succ)
    assert (await waiting())[succ] is False


async def test_another_credential_cannot_succeed_a_reset_session(_embedder: None) -> None:
    r = await _ready()
    await _reset(r)
    with pytest.raises(UnprocessableError) as e:
        await _open(r.org, r.user, str(uuid.uuid4()), succeeds=r.sid)
    assert e.value.code is MessageCode.SESSION_SUCCESSION_INVALID


# --- adversarial verification of task ae1d48d1 (round 1) -----------------------


async def test_a_handoff_on_another_tasks_note_does_not_count(_embedder: None) -> None:
    """The session's own worker writes after the boundary, but on the work
    note of a task that is not the boundary's: that is not the handoff.

    Mutation: in ``handoff_written``, ``w.entity_id in notes`` dropped
    (survived the delivered suite)."""
    r = await _ready()
    # The boundary task's own work note exists (written before the boundary),
    # so the check reaches the writes rather than stopping at "no note".
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    first = await _decide(r.org, r.user, r.hooks, r.sid)
    assert first.action == "write_handoff"
    async with tenant_session(str(r.org), str(r.user)) as s:
        other = await tasks_svc.create_task(s, org_id=r.org, actor_id=r.user, title="Elsewhere")
        other_id = other.id
    await _write_handoff(r.org, r.user, r.agent, r.worker, other_id)
    second = await _decide(r.org, r.user, r.hooks, r.sid)
    assert (second.action, second.reason) == ("none", "no_handoff")
    assert await _resets(r.org, r.user, r.sid) == []


async def test_a_session_holding_two_tasks_opens_no_boundary(_embedder: None) -> None:
    """Which task's note carries the handoff would be a guess.

    Mutation: the ``len(held) > 1`` guard disabled (survived)."""
    r = await _ready()
    await _held_task(r.org, r.user, r.agent, r.worker)
    decided = await _decide(r.org, r.user, r.hooks, r.sid)
    assert (decided.action, decided.reason) == ("none", "several_tasks")


async def test_a_move_into_a_working_state_is_no_boundary(_embedder: None) -> None:
    """A task moved into a state that neither checks work nor ends it (here
    todo -> in_progress) did not leave the work: no boundary, and the
    session is not released for a reset (scope item 2).

    Mutation: the ``checks_work``/``is_terminal`` filter of ``_delivered``
    dropped (survived). The session holds no task after the move, so the
    boundary would be opened on the moved task alone."""
    org, user = await _org()
    await _authorize(org, user)
    states = await _stations(org, user)
    hooks, agent = str(uuid.uuid4()), str(uuid.uuid4())
    sid, key, _ = await _open(org, user, hooks)
    await _set_arm(org, user, sid, "B")
    worker = await _worker(org, user, agent, key)
    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="Start it")
        task_id = task.id
    await _prompt(org, user, hooks, sid)
    # The move ends the lease taken for it (a lease lasts one state).
    await _move(org, user, agent, worker, task_id, states["in_progress"])
    decided = await _decide(org, user, hooks, sid, head_moved=False)
    assert (decided.action, decided.reason) == ("none", "no_boundary")


async def test_the_successor_of_a_delivered_task_does_not_take_it_back(
    _embedder: None,
) -> None:
    """A boundary on a task the session delivered (and no longer holds)
    tells the successor not to take it back.

    Mutation: ``Resume.retake`` always True (survived)."""
    org, user = await _org()
    await _authorize(org, user)
    states = await _stations(org, user)
    hooks, agent = str(uuid.uuid4()), str(uuid.uuid4())
    sid, key, _ = await _open(org, user, hooks)
    await _set_arm(org, user, sid, "B")
    worker = await _worker(org, user, agent, key)
    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="Deliver it")
        task_id = task.id
    await _prompt(org, user, hooks, sid)
    await _move(org, user, agent, worker, task_id, states["in_progress"])
    await _move(org, user, agent, worker, task_id, states["verify"])
    asked = await _decide(org, user, hooks, sid, head_moved=False)
    assert (asked.action, asked.held) == ("write_handoff", False)
    await _write_handoff(org, user, agent, worker, task_id)
    assert (await _decide(org, user, hooks, sid)).action == "reset"
    _, _, resume = await _open(org, user, hooks, succeeds=sid)
    assert resume is not None
    assert (resume.task_id, resume.retake) == (task_id, False)


# ---------------------------------------------------------------------------
# The order: redeemed once, by the credential that opened the session
# ---------------------------------------------------------------------------


async def test_a_reset_hands_out_its_order_token_once(_embedder: None) -> None:
    """The decision carries a single-use token; the same turn asked again
    answers reset with none, and the server keeps only its hash."""
    r = await _ready()
    began = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=30)
    decided = await _reset(r, turn_started=began)
    assert decided.order_token
    again = await _decide(r.org, r.user, r.hooks, r.sid)
    assert again.action == "reset"
    assert again.order_token is None
    async with tenant_session(str(r.org), str(r.user)) as s:
        row = (
            await s.execute(
                select(AgentSessionBoundary).where(AgentSessionBoundary.session_id == r.sid)
            )
        ).scalar_one()
    assert row.order_token_hash is not None
    assert decided.order_token not in row.order_token_hash
    assert row.turn_started_at == began


async def test_an_order_is_redeemed_once_for_its_turn(_embedder: None) -> None:
    """The redemption names the conversation and the turn's start as the
    hook read it, once; the second is refused.

    Mutation: the ``redeemed_at IS NULL`` condition dropped from the
    update."""
    r = await _ready()
    began = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=30)
    decided = await _reset(r, turn_started=began)
    done = await _redeem(r, decided.order_token)
    assert done.turn_started == began
    async with tenant_session(str(r.org), str(r.user)) as s:
        host = (
            await s.execute(select(AgentSession.host_ref).where(AgentSession.id == r.sid))
        ).scalar_one()
    assert done.host_ref == host
    with pytest.raises(UnprocessableError) as e:
        await _redeem(r, decided.order_token)
    assert e.value.code is MessageCode.SESSION_RESET_NOT_REDEEMABLE


async def test_two_redemptions_at_once_are_one(_embedder: None) -> None:
    """Two launchers (or one and a replay) redeeming the same order at the
    same moment: the database lets one through."""
    r = await _ready()
    decided = await _reset(r)
    outcomes = await asyncio.gather(
        _redeem(r, decided.order_token),
        _redeem(r, decided.order_token),
        return_exceptions=True,
    )
    assert sum(isinstance(o, svc.Redeemed) for o in outcomes) == 1
    assert sum(isinstance(o, UnprocessableError) for o in outcomes) == 1


@pytest.mark.parametrize("what", ["token", "prompt", "no_reset"])
async def test_an_order_the_server_did_not_decide_is_not_redeemed(
    _embedder: None, what: str
) -> None:
    """Another token, another turn, or no reset at all: refused, and the
    real order stays redeemable.

    Mutations: the token not compared; the turn not compared."""
    r = await _ready()
    if what == "no_reset":
        with pytest.raises(UnprocessableError):
            await _redeem(r, "made-up")
        return
    decided = await _reset(r)
    with pytest.raises(UnprocessableError):
        if what == "token":
            await _redeem(r, "made-up")
        else:
            await _redeem(r, decided.order_token, prompt=str(uuid.uuid4()))
    await _redeem(r, decided.order_token)


async def test_an_order_is_not_redeemed_once_the_project_is_revoked(_embedder: None) -> None:
    """Revoking stops a reset decided and not yet carried out.

    Mutation: the authorization not read at the redemption."""
    r = await _ready()
    decided = await _reset(r)
    async with _person(r.org, r.user) as s:
        await svc.revoke(s, org_id=r.org, actor_id=r.user, project=PROJECT)
    with pytest.raises(UnprocessableError):
        await _redeem(r, decided.order_token)


async def test_an_order_is_not_redeemed_once_the_session_went_on(_embedder: None) -> None:
    """A turn begun after the decision: the conversation was not cleared
    for this reset, and is not cleared now.

    Mutation: ``_went_on`` not read at the redemption."""
    r = await _ready()
    decided = await _reset(r)
    await _prompt(r.org, r.user, r.hooks, r.sid)
    with pytest.raises(UnprocessableError):
        await _redeem(r, decided.order_token)


async def test_only_the_opening_credential_redeems(_embedder: None) -> None:
    """The session's agent (its MCP token) holds the shell the socket is
    reachable from; it cannot redeem with its own credential."""
    r = await _ready()
    decided = await _reset(r)
    with pytest.raises(NotFoundError):
        await _redeem(r, decided.order_token, hooks=r.agent)
    await _redeem(r, decided.order_token)


async def test_an_expired_lease_is_not_held(_embedder: None) -> None:
    """A lease past its expiry holds nothing: the session holds no task, and
    a turn that only moved ``HEAD`` has no task to hand off.

    Mutation: the expiry dropped from the held leases (survived round 2 as
    C24)."""
    r = await _ready()
    async with tenant_session(str(r.org), str(r.user)) as s:
        await s.execute(
            update(TaskLease)
            .where(TaskLease.task_id == r.task)
            .values(expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1))
        )
    decided = await _decide(r.org, r.user, r.hooks, r.sid)
    assert (decided.action, decided.reason) == ("none", "no_task")
