"""Second verification of task 47f6a1d0 (awaits_start, docs/adr/0113), at b27cb353.

Each test is a door a model can use to start a task a dependency holds back
without the start guard (trg_tasks_start_guard, migration 0088) refusing it.
The guard judges ONE write of ``tasks.state_id``: out of a state that awaits
a start, into one that neither awaits a start nor is terminal. What it does
not judge:

- a start in two moves, through a terminal state that does not close work
  (``dropped``), which the guard admits as "dropping is not starting", and
  then out of it into work, which leaves no awaiting state;
- the edge itself: a model removes the dependency, then moves the task;
- the start-to-start predicate's other half, ``actual_start``: a model
  writes it on a predecessor that is itself held back, which counts that
  predecessor as started and releases its start-to-start successor.

Each asserts the property ADR-0113 states ("No model starts a task a
dependency holds back") and is marked xfail(strict=True) where b27cb353
violates it, so the day a door is closed the mark has to go.
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from sqlalchemy import select
from test_awaits_start import _Ws  # type: ignore[import-not-found]
from test_verification_record import AGENT, PERSON, _embedder  # type: ignore[import-not-found]

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import ConflictError, ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.dependency import DependencyType, TaskDependency
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import dependencies as dep_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.auth import signup

__all__ = ["_embedder"]

STATES = [
    wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
    wf_svc.StateSpec(name="working", ord=1),
    wf_svc.StateSpec(name="checking", ord=2, checks_work=True),
    wf_svc.StateSpec(name="closed", ord=3, is_terminal=True),
    wf_svc.StateSpec(name="dropped", ord=4, is_terminal=True, closes_work=False),
]
# A dropped task may be taken up again: an ordinary edge in a workflow.
TRANSITIONS = [
    ("queued", "working"),
    ("queued", "dropped"),
    ("dropped", "working"),
    ("working", "checking"),
    ("checking", "closed"),
    ("checking", "queued"),
]


async def _ws() -> _Ws:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="AWAITS-R2",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        w = await wf_svc.create_workflow(
            s,
            org_id=r.org_id,
            actor_id=r.user_id,
            name=f"r2-{uuid.uuid4().hex[:8]}",
            states=STATES,
            transitions=TRANSITIONS,
        )
        await wf_svc.set_default_workflow(s, org_id=r.org_id, actor_id=r.user_id, workflow_id=w.id)
        rows = (
            (await s.execute(select(WorkflowState).where(WorkflowState.workflow_id == w.id)))
            .scalars()
            .all()
        )
    return _Ws(r.org_id, r.user_id, {row.name: row.id for row in rows})


async def _attempt(ws: _Ws, held: uuid.UUID, steps: list[str], worker: uuid.UUID) -> bool:
    """Whether a model's moves along ``steps`` end with ``held`` in work."""
    try:
        for i, into in enumerate(steps):
            if i:  # a move gives the hold back: take it again, which is admitted
                await ws.take(held, worker)
            await ws.move(AGENT, held, into, worker)
    except (ConflictError, ForbiddenError) as exc:
        assert exc.code in (MessageCode.TASK_HELD_BACK,) or isinstance(exc, ForbiddenError), exc
        return False
    return await ws.state_of(held) == ws.states["working"]


@pytest.mark.xfail(
    strict=True,
    reason="b27cb353: the guard admits a move into a non-closing terminal state and "
    "judges the next move by its OLD state only, which no longer awaits a start",
)
async def test_a_model_does_not_start_a_held_back_task_through_a_dropped_state(
    _embedder: None,
) -> None:
    ws = await _ws()
    pred = await ws.task()
    held = await ws.task()
    await ws.depends(pred, held, DependencyType.FS)
    worker = await ws.worker()
    await ws.take(held, worker)
    # The direct start is refused, as the delivery's own test shows.
    with pytest.raises(ConflictError):
        await ws.move(AGENT, held, "working", worker)
    started = await _attempt(ws, held, ["dropped", "working"], worker)
    assert not started, (
        "a model moved a task its open finish-to-start predecessor holds back "
        "queued -> dropped -> working; the predecessor is still in 'queued'"
    )


@pytest.mark.xfail(
    strict=True,
    reason="b27cb353: remove_dependency is open to any member, model included, "
    "and the guard reads the edges as they are after the removal",
)
async def test_a_model_does_not_start_a_held_back_task_by_removing_its_dependency(
    _embedder: None,
) -> None:
    ws = await _ws()
    pred = await ws.task()
    held = await ws.task()
    await ws.depends(pred, held, DependencyType.FS)
    worker = await ws.worker()
    await ws.take(held, worker)
    removed = True
    try:
        async with tenant_session(str(ws.org), str(ws.user), worker_id=worker, **AGENT) as s:  # type: ignore[arg-type]
            dep_id = (
                await s.execute(
                    select(TaskDependency.id).where(TaskDependency.successor_id == held)
                )
            ).scalar_one()
            await dep_svc.remove_dependency(
                s, org_id=ws.org, actor_id=ws.user, dependency_id=dep_id
            )
    except (ConflictError, ForbiddenError):
        removed = False
    started = removed and await _attempt(ws, held, ["working"], worker)
    assert not started, (
        "a model removed the finish-to-start edge of a held-back task and then "
        "started it; the predecessor is still in 'queued'"
    )


@pytest.mark.xfail(
    strict=True,
    reason="b27cb353: actual_start is writable by a model (set_schedule_fields), and "
    "the start-to-start predicate counts it as a start whatever holds the predecessor",
)
async def test_a_model_does_not_release_a_start_to_start_successor_by_writing_actual_start(
    _embedder: None,
) -> None:
    ws = await _ws()
    gate = await ws.task()  # open: holds ``pred`` back, finish to start
    pred = await ws.task()
    succ = await ws.task()
    await ws.depends(gate, pred, DependencyType.FS)
    await ws.depends(pred, succ, DependencyType.SS)
    worker = await ws.worker()
    # pred may not be started by a model: the guard refuses it.
    await ws.take(pred, worker)
    with pytest.raises(ConflictError):
        await ws.move(AGENT, pred, "working", worker)
    # ...but a model may write that it started, without moving it.
    wrote = True
    try:
        async with tenant_session(str(ws.org), str(ws.user), worker_id=worker, **AGENT) as s:  # type: ignore[arg-type]
            version = (await tasks_svc.get_task(s, org_id=ws.org, task_id=pred)).version
            await tasks_svc.set_schedule_fields(
                s,
                org_id=ws.org,
                actor_id=ws.user,
                task_id=pred,
                expected_version=version,
                values={"actual_start": dt.datetime.now(dt.UTC)},
            )
    except (ConflictError, ForbiddenError):
        wrote = False
    await ws.take(succ, worker)
    started = wrote and await _attempt(ws, succ, ["working"], worker)
    assert not started, (
        "a model wrote actual_start on a predecessor that is itself held back and "
        "still 'queued', which released and started its start-to-start successor"
    )
    assert await ws.state_of(pred) == ws.states["queued"]


async def test_a_person_still_takes_a_held_back_task_through_a_dropped_state(
    _embedder: None,
) -> None:
    """Control for the first attack: the detour is open to a person, which the
    ADR admits, so the xfail above is about the model alone."""
    ws = await _ws()
    pred = await ws.task()
    held = await ws.task()
    await ws.depends(pred, held, DependencyType.FS)
    await ws.move(PERSON, held, "dropped")
    await ws.move(PERSON, held, "working")
    assert await ws.state_of(held) == ws.states["working"]


async def test_a_model_carries_on_work_a_person_started_on_a_held_back_task(
    _embedder: None,
) -> None:
    """The guard judges a move OUT OF a state that awaits a start: once a
    person started a held-back task, a model moves it on. Kills the mutant
    of tasks_start_guard that ignores the old state's flag, which no test of
    the delivery killed."""
    ws = await _ws()
    pred = await ws.task()
    held = await ws.task()
    await ws.depends(pred, held, DependencyType.FS)
    await ws.move(PERSON, held, "working")
    worker = await ws.worker()
    await ws.take(held, worker)
    await ws.move(AGENT, held, "checking", worker)
    assert await ws.state_of(held) == ws.states["checking"]


async def test_a_deleted_predecessor_holds_nothing_back_from_a_model(
    _embedder: None,
) -> None:
    """A deleted predecessor holds nothing back, in readiness and in the
    trigger alike. Kills the mutant of tasks_start_guard without
    ``p.deleted_at IS NULL``, which no test of the delivery killed."""
    ws = await _ws()
    pred = await ws.task()
    held = await ws.task()
    await ws.depends(pred, held, DependencyType.FS)
    async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
        version = (await tasks_svc.get_task(s, org_id=ws.org, task_id=pred)).version
        await tasks_svc.soft_delete_task(
            s, org_id=ws.org, actor_id=ws.user, task_id=pred, expected_version=version
        )
    worker = await ws.worker()
    await ws.take(held, worker)
    await ws.move(AGENT, held, "working", worker)
    assert await ws.state_of(held) == ws.states["working"]
