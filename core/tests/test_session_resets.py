"""The boundary rule restarts a session at a successful boundary
(docs/adr/0119), against Postgres.

Each test pins one refusal the design was shaped against, and one the
happy path: no reset without a handoff written on the server by the
session's own worker after the boundary; none after a failure; none of a
session whose turn went on; none outside a project its person authorized,
or in arm A; only a person authorizes; one successor per reset, and the
successor takes back the task the old session held.

The hooks and the relay are one ``mcp_token`` subject (the CLI's), the
agent inside the session another (its MCP token), the person on the web
``human_api`` with no subject: what the server sees of each.

Each guard below was observed failing (pytest exit 1) against the mutation
of ``services/session_resets.py`` named beside it as ``Mutation:``, applied
alone, on 2026-12-12 on branch reset-boundary, and passing once it was
reverted.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import select, update

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ForbiddenError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_session import AgentSession, Attention, SessionAgent
from mycelium_core.models.agent_session_message import (
    AgentSessionMessage,
    MessageKind,
    MessageState,
)
from mycelium_core.models.agent_session_reset import AgentSessionBoundary
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import agent_sessions as sessions_svc
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import note_parts as parts_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import session_messages as messages_svc
from mycelium_core.services import session_resets as svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.auth import signup

CC = SessionAgent.CLAUDE_CODE
PROJECT = "humus"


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


async def _step(
    org: uuid.UUID,
    user: uuid.UUID,
    hooks: str,
    sid: uuid.UUID,
    *,
    head_moved: bool = True,
    failed: bool = False,
) -> svc.Step:
    async with _token(org, user, hooks) as s:
        return await svc.step(
            s, org_id=org, actor_id=user, session_id=sid, head_moved=head_moved, failed=failed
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


async def _messages(org: uuid.UUID, user: uuid.UUID, sid: uuid.UUID) -> list[AgentSessionMessage]:
    async with tenant_session(str(org), str(user)) as s:
        return list(
            (
                await s.execute(
                    select(AgentSessionMessage).where(AgentSessionMessage.session_id == sid)
                )
            )
            .scalars()
            .all()
        )


async def _claim(
    org: uuid.UUID,
    user: uuid.UUID,
    hooks: str,
    sid: uuid.UUID,
    kinds: frozenset[MessageKind] = frozenset(MessageKind),
) -> messages_svc.Claimed | None:
    async with _token(org, user, hooks) as s:
        return await messages_svc.claim(s, org_id=org, actor_id=user, session_id=sid, kinds=kinds)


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
    """Mutation: the two arm checks removed from ``step``; the arm-A and the
    no-arm cases failed. Mutation: the authorization check removed from
    ``step``; the unauthorized case failed."""
    r = await _ready(authorize=authorize, arm=arm)
    first = await _step(r.org, r.user, r.hooks, r.sid)
    assert (first.action, first.reason) == ("none", reason)
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    second = await _step(r.org, r.user, r.hooks, r.sid)
    assert second.action == "none"
    assert await _messages(r.org, r.user, r.sid) == []


async def test_a_revoked_project_stops_a_reset_already_queued(_embedder: None) -> None:
    """Mutation: the authorization check removed from ``claimable``."""
    r = await _ready()
    await _step(r.org, r.user, r.hooks, r.sid)
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    assert (await _step(r.org, r.user, r.hooks, r.sid)).action == "reset_queued"
    async with _person(r.org, r.user) as s:
        await svc.revoke(s, org_id=r.org, actor_id=r.user, project=PROJECT)
    assert await _claim(r.org, r.user, r.hooks, r.sid) is None
    [m] = await _messages(r.org, r.user, r.sid)
    assert m.state == MessageState.NOT_DELIVERED.value
    assert m.failure == "the project is no longer authorized for resets"


async def test_a_revoked_project_accepts_no_successor(_embedder: None) -> None:
    """Revoked between the claim and the successor's start: the succession
    is refused, so the reset fails and nothing is closed by it.

    Mutation: the authorization check removed from ``open_session``;
    observed failing on 2026-12-12 (the successor was accepted)."""
    r = await _ready()
    await _step(r.org, r.user, r.hooks, r.sid)
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    await _step(r.org, r.user, r.hooks, r.sid)
    assert await _claim(r.org, r.user, r.hooks, r.sid) is not None
    async with _person(r.org, r.user) as s:
        await svc.revoke(s, org_id=r.org, actor_id=r.user, project=PROJECT)
    with pytest.raises(UnprocessableError) as e:
        await _open(r.org, r.user, r.hooks, succeeds=r.sid)
    assert e.value.code is MessageCode.SESSION_SUCCESSION_INVALID


async def test_no_reset_without_a_handoff(_embedder: None) -> None:
    """Mutation: ``handoff_written`` answers True without reading anything."""
    r = await _ready()
    first = await _step(r.org, r.user, r.hooks, r.sid)
    assert (first.action, first.task_id, first.held) == ("write_handoff", r.task, True)
    second = await _step(r.org, r.user, r.hooks, r.sid)
    assert (second.action, second.reason) == ("none", "no_handoff")
    assert await _messages(r.org, r.user, r.sid) == []


async def test_a_handoff_written_by_another_session_does_not_count(_embedder: None) -> None:
    """Mutation: in ``handoff_written``, the session's workers replaced by
    every worker of the workspace."""
    r = await _ready()
    await _step(r.org, r.user, r.hooks, r.sid)
    other_hooks, other_agent = str(uuid.uuid4()), str(uuid.uuid4())
    _, other_key, _ = await _open(r.org, r.user, other_hooks)
    other_worker = await _worker(r.org, r.user, other_agent, other_key)
    await _write_handoff(r.org, r.user, other_agent, other_worker, r.task)
    second = await _step(r.org, r.user, r.hooks, r.sid)
    assert (second.action, second.reason) == ("none", "no_handoff")
    assert await _messages(r.org, r.user, r.sid) == []


async def test_a_handoff_written_before_the_boundary_does_not_count(_embedder: None) -> None:
    """Mutation: in ``handoff_written``, the boundary's start replaced by the
    epoch."""
    r = await _ready()
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    first = await _step(r.org, r.user, r.hooks, r.sid)
    assert first.action == "write_handoff"
    second = await _step(r.org, r.user, r.hooks, r.sid)
    assert (second.action, second.reason) == ("none", "no_handoff")


async def test_no_reset_after_a_failure(_embedder: None) -> None:
    """Mutation: the failure branch of ``step`` disabled (``if False:``)."""
    r = await _ready()
    failed = await _step(r.org, r.user, r.hooks, r.sid, failed=True)
    assert (failed.action, failed.reason) == ("none", "failure")
    # A failure after the instruction ends the boundary too.
    await _prompt(r.org, r.user, r.hooks, r.sid)
    assert (await _step(r.org, r.user, r.hooks, r.sid)).action == "write_handoff"
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    after = await _step(r.org, r.user, r.hooks, r.sid, failed=True)
    assert (after.action, after.reason) == ("none", "failure")
    assert await _messages(r.org, r.user, r.sid) == []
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
    step = await _step(r.org, r.user, r.hooks, r.sid, head_moved=False)
    assert (step.action, step.reason) == ("none", "no_boundary")


async def test_a_turn_begun_after_the_boundary_lapses_it(_embedder: None) -> None:
    """The session, or its person, went on: the handoff asked for belongs to
    a boundary that no longer is one."""
    r = await _ready()
    await _step(r.org, r.user, r.hooks, r.sid)
    await _prompt(r.org, r.user, r.hooks, r.sid)
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    step = await _step(r.org, r.user, r.hooks, r.sid, head_moved=False)
    assert (step.action, step.reason) == ("none", "no_boundary")
    assert await _messages(r.org, r.user, r.sid) == []


async def test_no_reset_of_a_session_whose_turn_went_on(_embedder: None) -> None:
    """A reset queued, then a turn begins before the relay claims it: the
    session is busy, and the reset is not handed out.

    Mutation: ``claimable`` answers None where a turn began after the reset
    was queued."""
    r = await _ready()
    await _step(r.org, r.user, r.hooks, r.sid)
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    assert (await _step(r.org, r.user, r.hooks, r.sid)).action == "reset_queued"
    await _prompt(r.org, r.user, r.hooks, r.sid)
    assert await _claim(r.org, r.user, r.hooks, r.sid) is None
    [m] = await _messages(r.org, r.user, r.sid)
    assert (m.state, m.failure) == (
        MessageState.NOT_DELIVERED.value,
        "a turn began after the reset was queued",
    )


async def test_a_relay_that_does_not_carry_out_resets_is_never_handed_one(
    _embedder: None,
) -> None:
    r = await _ready()
    await _step(r.org, r.user, r.hooks, r.sid)
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    await _step(r.org, r.user, r.hooks, r.sid)
    assert (
        await _claim(
            r.org, r.user, r.hooks, r.sid, frozenset({MessageKind.TEXT, MessageKind.CLOSE})
        )
        is None
    )
    [m] = await _messages(r.org, r.user, r.sid)
    assert m.state == MessageState.QUEUED.value


async def test_a_task_delivered_in_the_turn_is_a_boundary_with_nothing_to_retake(
    _embedder: None,
) -> None:
    org, user = await _org()
    await _authorize(org, user)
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
        states = {
            r.name: r.id
            for r in (
                await s.execute(select(WorkflowState).where(WorkflowState.workflow_id == w.id))
            )
            .scalars()
            .all()
        }
    hooks, agent = str(uuid.uuid4()), str(uuid.uuid4())
    sid, key, _ = await _open(org, user, hooks)
    await _set_arm(org, user, sid, "B")
    worker = await _worker(org, user, agent, key)
    task_id = await _held_task(org, user, agent, worker)
    await _prompt(org, user, hooks, sid)
    for state in ("in_progress", "verify"):
        async with _agent(org, user, agent, worker) as s:
            await leases_svc.acquire(
                s, org_id=org, actor_id=user, task_id=task_id, worker_id=worker
            )
            t = await tasks_svc.get_task(s, org_id=org, task_id=task_id)
            await tasks_svc.set_state(
                s,
                org_id=org,
                actor_id=user,
                task_id=task_id,
                expected_version=t.version,
                state_id=states[state],
                worker_id=worker,
            )
    step = await _step(org, user, hooks, sid, head_moved=False)
    assert (step.action, step.task_id, step.held) == ("write_handoff", task_id, False)


# --- the happy path ---------------------------------------------------------


async def test_a_reset_closes_the_session_and_its_successor_takes_the_task_back(
    _embedder: None,
) -> None:
    """The successor opens while its reset is still claimed: the launcher
    typed /clear, and the new conversation's SessionStart arrives before the
    relay reports. Its acceptance delivers the reset and closes the previous
    session with its leases; the relay's report afterwards changes nothing.

    Mutations: the check that the reset has no successor yet (``taken``)
    removed from ``open_session``; a successor accepted only for a reset
    already delivered (``in_flight`` dropped), observed failing with
    SESSION_SUCCESSION_INVALID on 2026-12-12."""
    r = await _ready()
    asked = await _step(r.org, r.user, r.hooks, r.sid)
    assert asked.action == "write_handoff"
    note_id = await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    queued = await _step(r.org, r.user, r.hooks, r.sid)
    assert (queued.action, queued.task_id) == ("reset_queued", r.task)
    # Asking again changes nothing: one reset per boundary.
    assert (await _step(r.org, r.user, r.hooks, r.sid)).action == "reset_queued"
    claimed = await _claim(r.org, r.user, r.hooks, r.sid)
    assert claimed is not None
    assert (claimed.kind, claimed.text) == (MessageKind.RESET, "")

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
    async with tenant_session(str(r.org), str(r.user)) as s:
        row = (await s.execute(select(AgentSession).where(AgentSession.id == r.sid))).scalar_one()
        assert row.closed_at is not None
        live = (
            await s.execute(
                select(TaskLease.id).where(
                    TaskLease.task_id == r.task, TaskLease.released_at.is_(None)
                )
            )
        ).first()
    assert live is None  # the close freed it, as a person's close does
    async with _token(r.org, r.user, r.hooks) as s:
        view = await messages_svc.record_outcome(
            s,
            org_id=r.org,
            actor_id=r.user,
            message_id=claimed.id,
            delivered=False,
            failure="late",
        )
    assert view.status == "delivered"  # the successor's acceptance is what delivered it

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
    await _step(r.org, r.user, r.hooks, r.sid)
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    await _step(r.org, r.user, r.hooks, r.sid)
    assert await _claim(r.org, r.user, r.hooks, r.sid) is not None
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


async def test_a_relay_cannot_deliver_a_reset_without_its_successor(_embedder: None) -> None:
    """Only the successor's opening delivers a reset: a relay that says it
    carried one out while no successor opened closes nothing.

    Mutation: ``record_outcome`` delivers a reset as it delivers a close
    (the behaviour of 7bb46b04); observed failing on 2026-12-12."""
    r = await _ready()
    await _step(r.org, r.user, r.hooks, r.sid)
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    await _step(r.org, r.user, r.hooks, r.sid)
    claimed = await _claim(r.org, r.user, r.hooks, r.sid)
    assert claimed is not None
    async with _token(r.org, r.user, r.hooks) as s:
        view = await messages_svc.record_outcome(
            s, org_id=r.org, actor_id=r.user, message_id=claimed.id, delivered=True
        )
    assert view.status == "claimed"
    async with tenant_session(str(r.org), str(r.user)) as s:
        row = (await s.execute(select(AgentSession).where(AgentSession.id == r.sid))).scalar_one()
        held = (
            await s.execute(
                select(TaskLease.id).where(
                    TaskLease.task_id == r.task, TaskLease.released_at.is_(None)
                )
            )
        ).first()
    assert row.closed_at is None
    assert held is not None


async def test_another_credential_cannot_succeed_a_reset_session(_embedder: None) -> None:
    r = await _ready()
    await _step(r.org, r.user, r.hooks, r.sid)
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    await _step(r.org, r.user, r.hooks, r.sid)
    assert await _claim(r.org, r.user, r.hooks, r.sid) is not None
    with pytest.raises(UnprocessableError) as e:
        await _open(r.org, r.user, str(uuid.uuid4()), succeeds=r.sid)
    assert e.value.code is MessageCode.SESSION_SUCCESSION_INVALID


async def test_a_failed_reset_closes_nothing(_embedder: None) -> None:
    """The launcher could not type /clear, or no successor opened in time:
    the relay reports the reset failed, the session stays open with its
    leases, and a successor arriving late is refused."""
    r = await _ready()
    await _step(r.org, r.user, r.hooks, r.sid)
    await _write_handoff(r.org, r.user, r.agent, r.worker, r.task)
    await _step(r.org, r.user, r.hooks, r.sid)
    claimed = await _claim(r.org, r.user, r.hooks, r.sid)
    assert claimed is not None
    async with _token(r.org, r.user, r.hooks) as s:
        await messages_svc.record_outcome(
            s,
            org_id=r.org,
            actor_id=r.user,
            message_id=claimed.id,
            delivered=False,
            failure="the session is busy",
        )
    async with tenant_session(str(r.org), str(r.user)) as s:
        row = (await s.execute(select(AgentSession).where(AgentSession.id == r.sid))).scalar_one()
        held = (
            await s.execute(
                select(TaskLease.id).where(
                    TaskLease.task_id == r.task, TaskLease.released_at.is_(None)
                )
            )
        ).first()
    assert row.closed_at is None
    assert held is not None
    with pytest.raises(UnprocessableError):
        await _open(r.org, r.user, r.hooks, succeeds=r.sid)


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
    first = await _step(r.org, r.user, r.hooks, r.sid)
    assert first.action == "write_handoff"
    async with tenant_session(str(r.org), str(r.user)) as s:
        other = await tasks_svc.create_task(s, org_id=r.org, actor_id=r.user, title="Elsewhere")
        other_id = other.id
    await _write_handoff(r.org, r.user, r.agent, r.worker, other_id)
    second = await _step(r.org, r.user, r.hooks, r.sid)
    assert (second.action, second.reason) == ("none", "no_handoff")
    assert await _messages(r.org, r.user, r.sid) == []


async def test_a_session_holding_two_tasks_opens_no_boundary(_embedder: None) -> None:
    """Which task's note carries the handoff would be a guess.

    Mutation: the ``len(held) > 1`` guard disabled (survived)."""
    r = await _ready()
    await _held_task(r.org, r.user, r.agent, r.worker)
    step = await _step(r.org, r.user, r.hooks, r.sid)
    assert (step.action, step.reason) == ("none", "several_tasks")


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
        await tasks_svc.set_state(
            s,
            org_id=org,
            actor_id=user,
            task_id=task_id,
            expected_version=t.version,
            state_id=state,
            worker_id=worker,
        )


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
    step = await _step(org, user, hooks, sid, head_moved=False)
    assert (step.action, step.reason) == ("none", "no_boundary")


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
    asked = await _step(org, user, hooks, sid, head_moved=False)
    assert (asked.action, asked.held) == ("write_handoff", False)
    await _write_handoff(org, user, agent, worker, task_id)
    assert (await _step(org, user, hooks, sid)).action == "reset_queued"
    assert await _claim(org, user, hooks, sid) is not None
    _, _, resume = await _open(org, user, hooks, succeeds=sid)
    assert resume is not None
    assert (resume.task_id, resume.retake) == (task_id, False)
