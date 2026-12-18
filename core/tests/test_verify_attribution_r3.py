"""Independent verification of task 06283377 (docs/adr/0115), round 3.

Attacks written by a verifier who did not write the feature, on 2.6 at
fa2e4c7a (migration 0084: the record of a move reads ``app.current_worker``).
Each test states what it attacks. A red test is a defect; the others pin a
boundary that held.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import select, text, update
from tests_helpers import as_agent, mcp_handoff

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.models.workflow import WorkflowDefinition, WorkflowState
from mycelium_core.services import agent_tokens as at_svc
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.auth import signup
from mycelium_core.services.taxonomy import create_project
from mycelium_mcp.gateway import execute_tool


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


@pytest.fixture
def _lease_rule() -> Iterator[None]:
    settings = get_settings()
    before = settings.task_lease_required_for_agents
    settings.task_lease_required_for_agents = True
    try:
        yield
    finally:
        settings.task_lease_required_for_agents = before


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="VERIFY-ATTRIB-R3",
        )
    return r.org_id, r.user_id


async def _token(org: uuid.UUID, user: uuid.UUID) -> tuple[str, uuid.UUID]:
    async with tenant_session(str(org), str(user)) as s:
        m = await at_svc.mint(s, org_id=org, actor_id=user, name="agent")
    return m.raw, m.token.id


async def _worker(org: uuid.UUID, user: uuid.UUID, token_id: uuid.UUID) -> uuid.UUID:
    async with tenant_session(
        str(org), str(user), actor_kind="mcp_token", actor_subject_id=str(token_id)
    ) as s:
        return (await workers_svc.open_worker(s, org_id=org, actor_id=user)).id


async def _project(
    org: uuid.UUID, user: uuid.UUID, *, station: bool, escalate_after: int | None = None
) -> tuple[uuid.UUID, dict[str, uuid.UUID]]:
    """A project with its own workflow, with or without a checking station."""
    specs = [
        wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
        wf_svc.StateSpec(name="working", ord=1),
    ]
    transitions = [("queued", "working")]
    if station:
        specs.append(wf_svc.StateSpec(name="checking", ord=2, checks_work=True))
        transitions += [("working", "checking"), ("checking", "closed"), ("checking", "working")]
    else:
        transitions += [("working", "closed")]
    specs.append(wf_svc.StateSpec(name="closed", ord=3, is_terminal=True))
    async with tenant_session(str(org), str(user)) as s:
        w = await wf_svc.create_workflow(
            s,
            org_id=org,
            actor_id=user,
            name=f"wf-{uuid.uuid4().hex[:8]}",
            states=specs,
            transitions=transitions,
        )
        project = await create_project(s, org_id=org, actor_id=user, name=uuid.uuid4().hex[:8])
        version = (
            await s.execute(
                select(ProjectProfile.version).where(ProjectProfile.tag_id == project.id)
            )
        ).scalar_one()
        await wf_svc.set_project_workflow(
            s,
            org_id=org,
            actor_id=user,
            project_tag_id=project.id,
            workflow_id=w.id,
            expected_version=version,
        )
        rows = (
            await s.execute(
                select(WorkflowState.name, WorkflowState.id).where(
                    WorkflowState.workflow_id == w.id
                )
            )
        ).all()
    if escalate_after is not None:
        async with tenant_session(str(org), str(user)) as s:
            changed = await s.execute(
                update(WorkflowDefinition)
                .where(WorkflowDefinition.id == w.id)
                .values(escalate_after_failures=escalate_after)
            )
            assert changed.rowcount == 1  # type: ignore[attr-defined]
    return project.id, {r.name: r.id for r in rows}


async def _rows(org: uuid.UUID, sql: str, task_id: uuid.UUID) -> list[Any]:
    async with tenant_session(str(org), str(uuid.uuid4())) as s:
        return list((await s.execute(text(sql), {"t": task_id})).all())


async def _ok(name: str, args: dict[str, Any]) -> dict[str, Any]:
    out = await execute_tool(name, args)
    assert isinstance(out, dict) and "error" not in out, (name, out)
    return out


async def _version(org: uuid.UUID, user: uuid.UUID, task_id: uuid.UUID) -> int:
    async with tenant_session(str(org), str(user)) as s:
        return (await tasks_svc.get_task(s, org_id=org, task_id=task_id)).version


async def _into_station(
    org: uuid.UUID,
    user: uuid.UUID,
    raw: str,
    author: uuid.UUID,
    project: uuid.UUID,
    states: dict[str, uuid.UUID],
) -> uuid.UUID:
    """A task of ``project`` the author worked and handed into the station."""
    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        task_id = (
            await tasks_svc.create_task(
                s, org_id=org, actor_id=user, title="station", tag_ids=[project]
            )
        ).id
    async with as_agent(raw):
        for state in ("working", "checking"):
            await _ok("task_lease_acquire", {"task_id": str(task_id), "worker_id": str(author)})
            if state == "checking":
                await mcp_handoff(str(task_id), str(author))
            await _ok(
                "set_task_state",
                {
                    "task_id": str(task_id),
                    "expected_version": await _version(org, user, task_id),
                    "state_id": str(states[state]),
                    "worker_id": str(author),
                },
            )
    return task_id


# ---------------------------------------------------------------------------
# c. The worker_id=None written by hand in realign_state
# ---------------------------------------------------------------------------


async def test_a_send_back_by_a_change_of_project_names_the_worker_of_the_call(
    _lease_rule: None,
) -> None:
    """``tasks.realign_state`` passes ``worker_id=None`` by hand to
    ``verifications.record`` and ``escalations.after_check`` (tasks.py
    1942 and 1954 at fa2e4c7a), which the delivery calls correct as "the
    worker that verifies". A model's worker takes a task out of a checking
    station by moving it to a project whose workflow has none: the move is
    now recorded under that worker (0084), the check under the model's
    identity (``checker_identity_id``), and its worker column is left empty;
    the escalation it raises (threshold 1) the same.

    The call has one worker (ADR-0115 point 4), and ``set_state`` records
    the same send-back, made by a state move, under it. A check whose
    checker is a model and whose worker is nobody is the "two sources for
    one fact" of round 2 moved one table over, and the session view
    (``agent_sessions``, which reads ``Verification.worker_id`` and
    ``TaskEscalation.worker_id``) does not see it as that worker's act."""
    org, user = await _org()
    raw, token_id = await _token(org, user)
    author, mover = await _worker(org, user, token_id), await _worker(org, user, token_id)
    a, a_states = await _project(org, user, station=True, escalate_after=1)
    b, _b_states = await _project(org, user, station=False)
    task_id = await _into_station(org, user, raw, author, a, a_states)
    async with as_agent(raw):
        await _ok(
            "move_task_to_project",
            {"task_id": str(task_id), "project_tag_id": str(b), "worker_id": str(mover)},
        )
    moves = await _rows(
        org,
        "SELECT kind, worker_id, mover_class FROM task_moves WHERE task_id = :t "
        "ORDER BY moved_at, id",
        task_id,
    )
    checks = await _rows(
        org,
        "SELECT outcome, cause, checker_class, checker_identity_id, worker_id "
        "FROM task_verifications WHERE task_id = :t ORDER BY recorded_at",
        task_id,
    )
    escalations = await _rows(
        org,
        "SELECT reason, raised_by_identity_id, worker_id FROM task_escalations WHERE task_id = :t",
        task_id,
    )
    assert moves[-1].worker_id == mover, moves
    realigned = [c for c in checks if c.cause == "realigned"]
    assert len(realigned) == 1, checks
    assert realigned[0].checker_class == "model", checks
    assert realigned[0].checker_identity_id is not None, checks
    observed = {
        "check": realigned[0].worker_id,
        "escalations": [(e.reason, e.worker_id) for e in escalations],
    }
    assert observed == {"check": mover, "escalations": [("rounds", mover)]}, observed


async def test_a_send_back_by_a_state_move_names_the_worker_of_the_call(
    _lease_rule: None,
) -> None:
    """The control of the test above: the same send-back made with
    ``set_task_state`` by the checker's worker records the check and the
    escalation under that worker. Held at fa2e4c7a."""
    org, user = await _org()
    raw, token_id = await _token(org, user)
    author, checker = await _worker(org, user, token_id), await _worker(org, user, token_id)
    a, a_states = await _project(org, user, station=True, escalate_after=1)
    task_id = await _into_station(org, user, raw, author, a, a_states)
    async with as_agent(raw):
        await _ok("task_lease_acquire", {"task_id": str(task_id), "worker_id": str(checker)})
        await _ok(
            "set_task_state",
            {
                "task_id": str(task_id),
                "expected_version": await _version(org, user, task_id),
                "state_id": str(a_states["working"]),
                "worker_id": str(checker),
                "report": {
                    "cause": "implementation",
                    "request": {
                        "context": "The check failed twice on the same output.",
                        "question": "Does the task go on as written?",
                        "options": [
                            {"label": "Go on", "consequence": "Another round."},
                            {"label": "Stop", "consequence": "The task is not done."},
                        ],
                        "recommended": "Go on",
                        "recommendation": "The failure is in the code, not the spec.",
                        "admits_other": True,
                    },
                },
            },
        )
    checks = await _rows(
        org, "SELECT worker_id FROM task_verifications WHERE task_id = :t", task_id
    )
    escalations = await _rows(
        org, "SELECT worker_id FROM task_escalations WHERE task_id = :t", task_id
    )
    assert [c.worker_id for c in checks] == [checker], checks
    assert [e.worker_id for e in escalations] == [checker], escalations


# ---------------------------------------------------------------------------
# b. Pooled connections: a worker never outlives its transaction
# ---------------------------------------------------------------------------


async def test_a_worker_does_not_leak_into_the_next_transaction_on_its_connection() -> None:
    """The trigger now reads ``app.current_worker`` for every armed move. If
    a call's worker survived its transaction on a pooled connection, the
    next call on that connection would record its move, a person's
    included, under the previous call's worker. Two transactions on one
    backend (checked by pid), the first a model's move under a worker, the
    second a person's move: the second reads no worker before it starts and
    records none."""
    org, user = await _org()
    _raw, token_id = await _token(org, user)
    worker = await _worker(org, user, token_id)
    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        t1 = (await tasks_svc.create_task(s, org_id=org, actor_id=user, title="one")).id
        t2 = (await tasks_svc.create_task(s, org_id=org, actor_id=user, title="two")).id
        initial = (await tasks_svc.get_task(s, org_id=org, task_id=t1)).state_id
        states = (
            await s.execute(
                select(WorkflowState).where(
                    WorkflowState.workflow_id
                    == select(WorkflowState.workflow_id)
                    .where(WorkflowState.id == initial)
                    .scalar_subquery()
                )
            )
        ).scalars()
        target = next(
            st.id for st in states if st.id != initial and not st.is_terminal and not st.checks_work
        )
    pids: list[int] = []
    for attempt in range(5):
        async with tenant_session(
            str(org),
            str(user),
            actor_kind="mcp_token",
            actor_subject_id=str(token_id),
            worker_id=worker,
        ) as s:
            pid1 = (await s.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            if attempt == 0:
                await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=t1, worker_id=worker)
                await tasks_svc.set_state(
                    s,
                    org_id=org,
                    actor_id=user,
                    task_id=t1,
                    expected_version=(await tasks_svc.get_task(s, org_id=org, task_id=t1)).version,
                    state_id=target,
                )
        async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
            pid2, before = (
                await s.execute(
                    text("SELECT pg_backend_pid(), current_setting('app.current_worker', true)")
                )
            ).one()
            pids.append(pid2)
            assert not before, before
            if pid1 == pid2:
                await tasks_svc.set_state(
                    s,
                    org_id=org,
                    actor_id=user,
                    task_id=t2,
                    expected_version=(await tasks_svc.get_task(s, org_id=org, task_id=t2)).version,
                    state_id=target,
                )
                break
    else:
        pytest.fail(f"never reused the connection: {pids}")
    # The raw connection too, outside tenant_session's own reset.
    from mycelium_core.db import get_engine

    async with get_engine().connect() as conn:
        raw_setting = (
            await conn.execute(text("SELECT current_setting('app.current_worker', true)"))
        ).scalar()
    assert not raw_setting, raw_setting
    m1 = await _rows(
        org, "SELECT worker_id FROM task_moves WHERE task_id = :t AND kind = 'move'", t1
    )
    m2 = await _rows(
        org,
        "SELECT worker_id, mover_class FROM task_moves WHERE task_id = :t AND kind = 'move'",
        t2,
    )
    assert [m.worker_id for m in m1] == [worker], m1
    assert [(m.worker_id, m.mover_class) for m in m2] == [(None, "person")], m2


def test_the_call_settings_are_transaction_local_everywhere() -> None:
    """``SET LOCAL`` (``set_config(..., true)``), never ``SET``, for the
    settings the move trigger reads: a session-level setting is what would
    leak a worker across pooled calls. Read from the source of every
    package that writes them."""
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parents[2]
    pattern = re.compile(
        r"set_config\(\s*'app\.(current_worker|move_task|move_principal|move_handed_over)'"
        r"\s*,[^)]*?,\s*(\w+)\s*\)"
    )
    plain_set = re.compile(r"\bSET\s+(SESSION\s+)?app\.(current_worker|move_)", re.IGNORECASE)
    seen: list[tuple[str, str]] = []
    for pkg in ("core/src", "api/src", "mcp/src", "cli/src", "worker"):
        for path in (root / pkg).rglob("*.py"):
            body = path.read_text(encoding="utf-8")
            for m in pattern.finditer(body):
                seen.append((str(path.relative_to(root)), m.group(2)))
            assert not plain_set.search(body), path
    for path in (root / "core/migrations/versions").glob("008*.py"):
        body = path.read_text(encoding="utf-8")
        for m in pattern.finditer(body):
            seen.append((str(path.relative_to(root)), m.group(2)))
    assert seen, "no writer found: the pattern is wrong"
    assert all(local == "true" for _p, local in seen), seen


# ---------------------------------------------------------------------------
# e. Migration 0084, stepped down and up over moves on record
# ---------------------------------------------------------------------------


def _alembic(step: str, revision: str) -> None:
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    getattr(command, step)(
        Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), revision
    )


async def _plain_task(org: uuid.UUID, user: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    """A task of the default workflow and a state it may be moved to."""
    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        t = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="m")
        initial = t.state_id
        wf_id = (
            await s.execute(select(WorkflowState.workflow_id).where(WorkflowState.id == initial))
        ).scalar_one()
        states = (
            await s.execute(select(WorkflowState).where(WorkflowState.workflow_id == wf_id))
        ).scalars()
        target = next(
            st.id for st in states if st.id != initial and not st.is_terminal and not st.checks_work
        )
    return t.id, target


async def _agent_move(
    org: uuid.UUID,
    user: uuid.UUID,
    token_id: uuid.UUID,
    worker: uuid.UUID,
    task_id: uuid.UUID,
    target: uuid.UUID,
) -> None:
    async with tenant_session(
        str(org),
        str(user),
        actor_kind="mcp_token",
        actor_subject_id=str(token_id),
        worker_id=worker,
    ) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task_id, worker_id=worker)
        await tasks_svc.set_state(
            s,
            org_id=org,
            actor_id=user,
            task_id=task_id,
            expected_version=(await tasks_svc.get_task(s, org_id=org, task_id=task_id)).version,
            state_id=target,
        )


async def _move_workers(org: uuid.UUID, task_id: uuid.UUID) -> list[uuid.UUID | None]:
    rows = await _rows(
        org,
        "SELECT worker_id FROM task_moves WHERE task_id = :t AND kind = 'move' "
        "ORDER BY moved_at, id",
        task_id,
    )
    return [r.worker_id for r in rows]


@pytest.mark.usefixtures("own_migrated_database")
async def test_0084_steps_down_to_0083_and_back_over_moves_on_record() -> None:
    """Downgrade to 0083 and upgrade again with moves recorded at each step.
    At head a model's move names its worker; at 0083 the old body reads
    ``app.move_worker``, which the service no longer sets, so a move made
    then names none (as the downgrade's docstring says) while a move armed
    by hand with ``app.move_worker`` names it (the body is restored, not
    just loadable); back at head the call's worker is read again; and no
    row recorded before is lost or rewritten by either step."""
    org, user = await _org()
    _raw, token_id = await _token(org, user)
    worker = await _worker(org, user, token_id)
    t_head, target = await _plain_task(org, user)
    t_down, _ = await _plain_task(org, user)
    t_hand, _ = await _plain_task(org, user)
    t_up, _ = await _plain_task(org, user)
    await _agent_move(org, user, token_id, worker, t_head, target)
    before = await _rows(
        org, "SELECT id, worker_id FROM task_moves WHERE task_id = :t AND kind = 'move'", t_head
    )
    await asyncio.to_thread(_alembic, "downgrade", "0083")
    try:
        # The service's move at 0083, written by hand in the session the
        # service opens: the code at head reads columns later migrations
        # added (workflow_states.awaits_start, 0088), so it does not run on
        # the 0083 schema. The session is the agent's, with its worker as
        # the call's (app.current_worker), and the write sets app.move_task
        # and not app.move_worker, as the service does: the head body would
        # read the call's worker, the 0083 body reads app.move_worker and
        # finds none, so this row tells the two bodies apart.
        async with tenant_session(
            str(org),
            str(user),
            actor_kind="mcp_token",
            actor_subject_id=str(token_id),
            worker_id=worker,
        ) as s:
            await s.execute(
                text("SELECT set_config('app.move_task', :t, true)"), {"t": str(t_down)}
            )
            await s.execute(
                text("UPDATE tasks SET state_id = :s WHERE id = :t"), {"s": target, "t": t_down}
            )
        async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
            await s.execute(
                text(
                    "SELECT set_config('app.move_task', :t, true),"
                    "       set_config('app.move_worker', :w, true)"
                ),
                {"t": str(t_hand), "w": str(worker)},
            )
            await s.execute(
                text("UPDATE tasks SET state_id = :s WHERE id = :t"), {"s": target, "t": t_hand}
            )
    finally:
        await asyncio.to_thread(_alembic, "upgrade", "head")
    await _agent_move(org, user, token_id, worker, t_up, target)
    after = await _rows(
        org, "SELECT id, worker_id FROM task_moves WHERE task_id = :t AND kind = 'move'", t_head
    )
    observed = {
        "head": [m.worker_id for m in before],
        "kept": after == before,
        "at_0083_service": await _move_workers(org, t_down),
        "at_0083_by_hand": await _move_workers(org, t_hand),
        "head_again": await _move_workers(org, t_up),
    }
    assert observed == {
        "head": [worker],
        "kept": True,
        "at_0083_service": [None],
        "at_0083_by_hand": [worker],
        "head_again": [worker],
    }, observed
