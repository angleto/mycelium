"""A state says whether a task in it has been started, and no model starts a
held-back task (task 47f6a1d0, docs/adr/0113, migration 0088).

Before ``awaits_start`` "not started" was read as "in the initial state", in
the pull's readiness gate and in the start-to-start predicate, and
``set_state`` did not ask about readiness at all. With a ``ready`` state
between ``queued`` and work, a runner pulling from ``ready`` took a task
whose finish-to-start predecessor was open, a predecessor moved to
``ready`` released its start-to-start successors, and a model could start a
held-back task by acquiring it and moving it.

Each test names the theorem of ``theory/Pull.sym`` it exercises.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import delete, select, update
from test_verification_record import AGENT, PERSON, _embedder  # type: ignore[import-not-found]
from tests_helpers import handoff_if_owed

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import ConflictError, DomainError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.dependency import DependencyType, TaskDependency
from mycelium_core.models.task import Task
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import dependencies as dep_svc
from mycelium_core.services import readiness
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services import workflow_io as wf_io
from mycelium_core.services.auth import signup

__all__ = ["_embedder"]


class _Ws:
    def __init__(self, org: uuid.UUID, user: uuid.UUID, states: dict[str, uuid.UUID]) -> None:
        self.org = org
        self.user = user
        self.states = states

    def session(self, who: dict[str, str]) -> object:
        return tenant_session(str(self.org), str(self.user), **who)  # type: ignore[arg-type]

    async def task(self, state: str = "queued") -> uuid.UUID:
        async with self.session(PERSON) as s:  # type: ignore[attr-defined]
            t = await tasks_svc.create_task(s, org_id=self.org, actor_id=self.user, title="w")
        if state != "queued":
            await self.move(PERSON, t.id, state)
        return t.id

    async def depends(self, pred: uuid.UUID, succ: uuid.UUID, kind: DependencyType) -> None:
        async with self.session(PERSON) as s:  # type: ignore[attr-defined]
            await dep_svc.add_dependency(
                s,
                org_id=self.org,
                actor_id=self.user,
                predecessor_id=pred,
                successor_id=succ,
                type=kind,
                reason="the order of the work",
            )

    async def worker(self) -> uuid.UUID:
        async with self.session(AGENT) as s:  # type: ignore[attr-defined]
            return (
                await workers_svc.open_worker(
                    s, org_id=self.org, actor_id=self.user, label="runner"
                )
            ).id

    async def move(
        self, who: dict[str, str], task_id: uuid.UUID, state: str, worker: uuid.UUID | None = None
    ) -> None:
        async with self.session(PERSON) as s:  # type: ignore[attr-defined]
            version = (await tasks_svc.get_task(s, org_id=self.org, task_id=task_id)).version
        async with self.session(who) as s:  # type: ignore[attr-defined]
            await handoff_if_owed(
                s,
                org_id=self.org,
                actor_id=self.user,
                task_id=task_id,
                into_state_id=self.states[state],
                worker_id=worker,
            )
            await tasks_svc.set_state(
                s,
                org_id=self.org,
                actor_id=self.user,
                task_id=task_id,
                expected_version=version,
                state_id=self.states[state],
                worker_id=worker,
            )

    async def take(self, task_id: uuid.UUID, worker: uuid.UUID) -> None:
        async with self.session(AGENT) as s:  # type: ignore[attr-defined]
            await leases_svc.acquire(
                s, org_id=self.org, actor_id=self.user, task_id=task_id, worker_id=worker
            )

    async def state_of(self, task_id: uuid.UUID) -> uuid.UUID:
        async with self.session(PERSON) as s:  # type: ignore[attr-defined]
            return (await tasks_svc.get_task(s, org_id=self.org, task_id=task_id)).state_id


STATES = [
    wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
    wf_svc.StateSpec(name="ready", ord=1, awaits_start=True),
    wf_svc.StateSpec(name="working", ord=2),
    wf_svc.StateSpec(name="checking", ord=3, checks_work=True),
    wf_svc.StateSpec(name="closed", ord=4, is_terminal=True),
    wf_svc.StateSpec(name="dropped", ord=5, is_terminal=True, closes_work=False),
]
TRANSITIONS = [
    ("queued", "ready"),
    ("queued", "working"),
    ("queued", "dropped"),
    ("ready", "queued"),
    ("ready", "working"),
    ("ready", "checking"),
    ("ready", "dropped"),
    ("working", "checking"),
    ("working", "queued"),
    ("checking", "closed"),
    ("checking", "queued"),
    ("checking", "ready"),
]


async def _ws() -> _Ws:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="AWAITS",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        w = await wf_svc.create_workflow(
            s,
            org_id=r.org_id,
            actor_id=r.user_id,
            name=f"ready-{uuid.uuid4().hex[:8]}",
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


# ----- what a workflow may say (AWAITS_NEVER_CLOSES) -------------------------


async def test_a_workflow_states_where_work_waits_and_is_refused_a_contradiction(
    _embedder: None,
) -> None:
    """AWAITS_NEVER_CLOSES: the initial state awaits a start, and a state that
    awaits one never closes work. Left out, the flag follows ``is_initial``
    for a new state and is kept for an existing one."""
    ws = await _ws()
    async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
        flags = {
            row.name: row.awaits_start
            for row in (
                await s.execute(
                    select(WorkflowState).where(WorkflowState.id.in_(ws.states.values()))
                )
            ).scalars()
        }
    assert flags == {
        "queued": True,
        "ready": True,
        "working": False,
        "checking": False,
        "closed": False,
        "dropped": False,
    }
    cases = {
        MessageCode.WORKFLOW_INITIAL_MUST_AWAIT_START: [
            wf_svc.StateSpec(name="a", is_initial=True, awaits_start=False),
            wf_svc.StateSpec(name="z", is_terminal=True),
        ],
        MessageCode.WORKFLOW_AWAITING_STATE_CLOSES: [
            wf_svc.StateSpec(name="a", is_initial=True),
            wf_svc.StateSpec(name="z", is_terminal=True, awaits_start=True),
        ],
    }
    for code, states in cases.items():
        with pytest.raises(DomainError) as exc:
            async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
                await wf_svc.create_workflow(
                    s,
                    org_id=ws.org,
                    actor_id=ws.user,
                    name=uuid.uuid4().hex[:8],
                    states=states,
                    transitions=[("a", "z")],
                )
        assert exc.value.code == code
    # The schema holds the same two rules against a write that skips the service.
    for values in ({"awaits_start": False}, {"closes_work": True}):
        with pytest.raises(Exception, match="ck_workflow_states_"):
            async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
                await s.execute(
                    update(WorkflowState)
                    .where(WorkflowState.id == ws.states["queued"])
                    .values(**values)
                )


async def test_an_editor_that_does_not_know_the_flag_keeps_it(_embedder: None) -> None:
    """An update that leaves ``awaits_start`` out keeps a ``ready`` marked."""
    ws = await _ws()
    async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
        wf_id = (
            await s.execute(
                select(WorkflowState.workflow_id).where(WorkflowState.id == ws.states["ready"])
            )
        ).scalar_one()
        current = await wf_svc.get_states(s, wf_id)
        await wf_svc.update_workflow(
            s,
            org_id=ws.org,
            actor_id=ws.user,
            workflow_id=wf_id,
            name="renamed",
            states=[
                wf_svc.StateEdit(
                    id=st.id,
                    name=st.name,
                    ord=st.ord,
                    is_initial=st.is_initial,
                    is_terminal=st.is_terminal,
                )
                for st in current
            ],
            transitions=TRANSITIONS,
        )
        ready = await s.get(WorkflowState, ws.states["ready"])
        await s.refresh(ready)
        assert ready.awaits_start is True


# ----- the pull (PULL_RESPECTS_READY) ----------------------------------------


async def test_a_pull_from_ready_skips_a_task_a_dependency_holds_back(_embedder: None) -> None:
    """PULL_RESPECTS_READY: pulling from any state that awaits a start, not
    only the initial one, hands out only a task no dependency holds back.
    PULL_ON_INITIAL_BREAKS: keyed on ``is_initial``, as before migration
    0088, the pull from ``ready`` handed out the held-back task, and this
    test fails (the perturbation of task 47f6a1d0)."""
    ws = await _ws()
    pred = await ws.task()
    held = await ws.task("ready")
    await ws.depends(pred, held, DependencyType.FS)
    worker = await ws.worker()
    with pytest.raises(NotFoundError) as exc:
        async with ws.session(AGENT) as s:  # type: ignore[attr-defined]
            await leases_svc.pull(
                s,
                org_id=ws.org,
                actor_id=ws.user,
                state_id=ws.states["ready"],
                worker_id=worker,
                transition_to=ws.states["working"],
            )
    assert exc.value.code == MessageCode.LEASE_QUEUE_EMPTY
    free = await ws.task("ready")
    async with ws.session(AGENT) as s:  # type: ignore[attr-defined]
        task, _ = await leases_svc.pull(
            s,
            org_id=ws.org,
            actor_id=ws.user,
            state_id=ws.states["ready"],
            worker_id=worker,
        )
    assert task.id == free


# ----- the start (START_RESPECTS_READY) --------------------------------------


async def test_no_model_starts_a_held_back_task_through_set_state(_embedder: None) -> None:
    """START_RESPECTS_READY, door ``set_state``: a model holding a task that a
    dependency holds back does not move it out of a state that awaits a
    start into work, nor straight into the checking station. It may move it
    between waiting states, and drop it. A person is not stopped."""
    ws = await _ws()
    pred = await ws.task()
    held = await ws.task("ready")
    await ws.depends(pred, held, DependencyType.FS)
    worker = await ws.worker()
    await ws.take(held, worker)
    for into in ("working", "checking"):
        with pytest.raises(ConflictError) as exc:
            await ws.move(AGENT, held, into, worker)
        assert exc.value.code == MessageCode.TASK_HELD_BACK, into
        assert str(pred) in str(exc.value.params), into
    await ws.move(AGENT, held, "queued", worker)
    assert await ws.state_of(held) == ws.states["queued"]
    await ws.move(PERSON, held, "working")
    assert await ws.state_of(held) == ws.states["working"]
    other = await ws.task("ready")
    await ws.depends(pred, other, DependencyType.FS)
    await ws.take(other, worker)
    await ws.move(AGENT, other, "dropped", worker)
    assert await ws.state_of(other) == ws.states["dropped"]


async def test_the_database_refuses_a_model_a_start_that_skips_every_service(
    _embedder: None,
) -> None:
    """START_RESPECTS_READY, every other door: the rule is the trigger
    ``tasks_start_guard`` (migration 0088), so an UPDATE of ``tasks.state_id``
    from a model's session that asks no service is refused all the same, and
    told ``task.held_back``. A person's is not."""
    ws = await _ws()
    pred = await ws.task()
    held = await ws.task()
    await ws.depends(pred, held, DependencyType.FS)
    start = update(Task).where(Task.id == held).values(state_id=ws.states["working"])
    with pytest.raises(ConflictError) as exc:
        async with ws.session(AGENT) as s:  # type: ignore[attr-defined]
            await s.execute(start)
    assert exc.value.code == MessageCode.TASK_HELD_BACK
    async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(start)
    assert await ws.state_of(held) == ws.states["working"]


async def test_a_predecessor_waiting_in_ready_has_not_started(_embedder: None) -> None:
    """The start-to-start predicate reads ``awaits_start``: a predecessor
    moved from ``queued`` to ``ready`` is still not started, so its
    successor stays held back. Before migration 0088 leaving the initial
    state released it."""
    ws = await _ws()
    pred = await ws.task()
    succ = await ws.task()
    await ws.depends(pred, succ, DependencyType.SS)
    await ws.move(PERSON, pred, "ready")
    async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
        assert await readiness.holding_back(s, task_id=succ) == [pred]
    await ws.move(PERSON, pred, "working")
    async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
        assert await readiness.holding_back(s, task_id=succ) == []


async def test_start_guard_agrees_with_readiness(_embedder: None) -> None:
    """The trigger's predicate is ``readiness.holds_back`` written in SQL.
    For every dependency type and every state of the predecessor, the
    trigger refuses a model's start exactly when the service says the
    successor is held back."""
    ws = await _ws()
    # A model writes on a task as a working session of its own (migration
    # 0079): the raw UPDATE names one, so what refuses it is the start guard.
    worker = await ws.worker()
    for kind in DependencyType:
        for pred_state in ("queued", "ready", "working", "checking", "closed", "dropped"):
            pred = await ws.task()
            if pred_state != "queued":
                await ws.move(PERSON, pred, "ready" if pred_state == "ready" else "working")
                if pred_state in ("checking", "closed"):
                    await ws.move(PERSON, pred, "checking")
                if pred_state == "closed":
                    await ws.move(PERSON, pred, "closed")
                if pred_state == "dropped":
                    await ws.move(PERSON, pred, "queued")
                    await ws.move(PERSON, pred, "dropped")
            succ = await ws.task()
            await ws.depends(pred, succ, kind)
            async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
                expected = bool(await readiness.holding_back(s, task_id=succ))
            refused = False
            try:
                async with ws.session({**AGENT, "worker_id": str(worker)}) as s:  # type: ignore[attr-defined]
                    await s.execute(
                        update(Task).where(Task.id == succ).values(state_id=ws.states["working"])
                    )
            except ConflictError as exc:
                assert exc.code == MessageCode.TASK_HELD_BACK
                refused = True
            assert refused == expected, (kind, pred_state)


async def test_the_start_guard_judges_every_way_into_work_at_the_raw_door(
    _embedder: None,
) -> None:
    """START_RESPECTS_READY, door RAW, STAMP_RESPECTS_READY and NEVER_STARTED
    (the run into ``dropped`` and back into work): the trigger
    alone, with no service in front of it, as a door written later meets
    it. For a model and a held-back task it refuses a move into work from a
    terminal state that does not close work (the two-move start through
    ``dropped``, second verification of task 47f6a1d0) and a write of
    ``actual_start`` while the task is not in work, whether it awaits its
    start or sits in a terminal state; it admits a move
    between two states of work, which starts nothing."""
    ws = await _ws()
    worker = await ws.worker()
    pred = await ws.task()
    held = await ws.task()
    await ws.depends(pred, held, DependencyType.FS)
    stamped = await ws.task()
    await ws.depends(pred, stamped, DependencyType.FS)
    stamped_dropped = await ws.task()
    await ws.depends(pred, stamped_dropped, DependencyType.FS)
    carried = await ws.task()
    await ws.depends(pred, carried, DependencyType.FS)
    await ws.move(PERSON, held, "dropped")
    await ws.move(PERSON, carried, "working")
    await ws.move(PERSON, stamped_dropped, "dropped")

    async def raw(task: uuid.UUID, **values: object) -> str | None:
        try:
            async with ws.session({**AGENT, "worker_id": str(worker)}) as s:  # type: ignore[attr-defined]
                await s.execute(update(Task).where(Task.id == task).values(**values))
        except ConflictError as exc:
            return str(exc.code)
        return None

    observed = {
        # Leaving a terminal state opens a new round (migration 0063), and
        # the raw write says so as a reopen does.
        "dropped_to_working": await raw(
            held, state_id=ws.states["working"], work_round=Task.work_round + 1
        ),
        "stamped_while_queued": await raw(stamped, actual_start=dt.datetime.now(dt.UTC)),
        "stamped_while_dropped": await raw(stamped_dropped, actual_start=dt.datetime.now(dt.UTC)),
        "working_to_checking": await raw(carried, state_id=ws.states["checking"]),
    }
    assert observed == {
        "dropped_to_working": MessageCode.TASK_HELD_BACK,
        "stamped_while_queued": MessageCode.TASK_HELD_BACK,
        "stamped_while_dropped": MessageCode.TASK_HELD_BACK,
        "working_to_checking": None,
    }


async def test_no_model_ends_a_hold_on_a_task_that_has_not_started(
    _embedder: None,
) -> None:
    """RELEASE_IS_A_PERSONS and NEVER_STARTED: a model does not end a hold on
    a task that has not started, by any of the three writes that end one
    (second verification of task 47f6a1d0, F2): removing or changing the
    edge, deleting the predecessor, dropping the predecessor without closing
    its work. Each is refused at the service's door and as a raw write; a
    person does each. A model still changes the edge of a successor already
    in work, and moves a predecessor into work, which ends no hold."""
    ws = await _ws()
    worker = await ws.worker()
    agent = {**AGENT, "worker_id": str(worker)}

    async def held_pair() -> tuple[uuid.UUID, uuid.UUID]:
        pred, succ = await ws.task(), await ws.task()
        await ws.depends(pred, succ, DependencyType.FS)
        return pred, succ

    async def edge_of(s: Any, succ: uuid.UUID) -> uuid.UUID:
        return (
            await s.execute(select(TaskDependency.id).where(TaskDependency.successor_id == succ))
        ).scalar_one()

    async def version(s: Any, task: uuid.UUID) -> int:
        return (await tasks_svc.get_task(s, org_id=ws.org, task_id=task)).version

    async def remove(s: Any, succ: uuid.UUID) -> None:
        await dep_svc.remove_dependency(
            s, org_id=ws.org, actor_id=ws.user, dependency_id=await edge_of(s, succ)
        )

    async def soft_delete(s: Any, task: uuid.UUID) -> None:
        await tasks_svc.soft_delete_task(
            s,
            org_id=ws.org,
            actor_id=ws.user,
            task_id=task,
            expected_version=await version(s, task),
        )

    async def as_agent(write: Callable[[Any], Awaitable[object]]) -> str | None:
        try:
            async with ws.session(agent) as s:  # type: ignore[attr-defined]
                await write(s)
        except ConflictError as exc:
            return str(exc.code)
        return None

    _, s1 = await held_pair()
    p2, s2 = await held_pair()
    p3, s3 = await held_pair()
    _, s4 = await held_pair()
    _, s5 = await held_pair()
    p6, _ = await held_pair()
    _, s7 = await held_pair()
    await ws.move(PERSON, s7, "working")
    await ws.take(p3, worker)
    observed = {
        "remove_edge": await as_agent(lambda s: remove(s, s1)),
        "delete_predecessor": await as_agent(lambda s: soft_delete(s, p2)),
        "drop_predecessor": await as_agent(
            lambda s: s.execute(
                update(Task).where(Task.id == p3).values(state_id=ws.states["dropped"])
            )
        ),
        "raw_delete_edge": await as_agent(
            lambda s: s.execute(delete(TaskDependency).where(TaskDependency.successor_id == s4))
        ),
        "raw_retype_edge": await as_agent(
            lambda s: s.execute(
                update(TaskDependency)
                .where(TaskDependency.successor_id == s5)
                .values(type=DependencyType.SS)
            )
        ),
        "edge_of_a_started_successor": await as_agent(lambda s: remove(s, s7)),
    }
    assert observed == {
        "remove_edge": MessageCode.TASK_HOLD_RELEASE,
        "delete_predecessor": MessageCode.TASK_HOLD_RELEASE,
        "drop_predecessor": MessageCode.TASK_HOLD_RELEASE,
        "raw_delete_edge": MessageCode.TASK_HOLD_RELEASE,
        "raw_retype_edge": MessageCode.TASK_HOLD_RELEASE,
        "edge_of_a_started_successor": None,
    }
    # A model moves the predecessor into work: that ends no hold.
    await ws.take(p6, worker)
    await ws.move(AGENT, p6, "working", worker)
    # A person ends each hold.
    async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
        await remove(s, s1)
        await soft_delete(s, p2)
    await ws.move(PERSON, p3, "dropped")
    for succ in (s1, s2, s3):
        async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
            assert not await readiness.holding_back(s, task_id=succ)


async def test_a_hard_delete_releases_only_what_dies_with_it(
    _embedder: None,
) -> None:
    """RELEASE_IS_A_PERSONS for a hard delete (fourth verification of task
    47f6a1d0, G1): the edge goes in the predecessor's ON DELETE CASCADE,
    after the row, so the hold is noted before the row goes and judged at
    the commit. A model's hard delete of a predecessor whose successor
    survives is refused, with the successor named. One that takes both ends,
    in either order and in one statement or two, releases nothing that
    survives and is admitted: emptying the bin, purging a project. A
    finished predecessor holds nothing, and a person is not stopped."""
    ws = await _ws()
    worker = await ws.worker()
    agent = {**AGENT, "worker_id": str(worker)}

    async def held_pair() -> tuple[uuid.UUID, uuid.UUID]:
        pred, succ = await ws.task(), await ws.task()
        await ws.depends(pred, succ, DependencyType.FS)
        return pred, succ

    async def hard_delete(who: dict[str, Any], *batches: list[uuid.UUID]) -> str | None:
        try:
            async with ws.session(who) as s:  # type: ignore[attr-defined]
                for ids in batches:
                    await s.execute(delete(Task).where(Task.id.in_(ids)))
        except ConflictError as exc:
            assert exc.code == MessageCode.TASK_HOLD_RELEASE
            return str(exc.params.get("successors"))
        return None

    async def exists(task: uuid.UUID) -> bool:
        async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
            return (await s.get(Task, task)) is not None

    p1, s1 = await held_pair()
    assert await hard_delete(agent, [p1]) == str(s1)
    assert await exists(p1)
    async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
        assert await readiness.holding_back(s, task_id=s1)

    # Both ends: one statement, then two in each order.
    p2, s2 = await held_pair()
    assert await hard_delete(agent, [p2, s2]) is None
    p3, s3 = await held_pair()
    assert await hard_delete(agent, [p3], [s3]) is None
    p4, s4 = await held_pair()
    assert await hard_delete(agent, [s4], [p4]) is None
    assert not any([await exists(t) for t in (p2, s2, p3, s3, p4, s4)])

    # A predecessor that closed its work holds nothing back.
    p5, s5 = await held_pair()
    for station in ("working", "checking", "closed"):
        await ws.move(PERSON, p5, station)
    assert await hard_delete(agent, [p5]) is None
    assert await exists(s5) and not await exists(p5)

    # A person ends the hold by a hard delete.
    p6, s6 = await held_pair()
    assert await hard_delete(PERSON, [p6]) is None
    async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
        assert not await readiness.holding_back(s, task_id=s6)


async def test_a_successor_in_the_bin_stays_held(
    _embedder: None,
) -> None:
    """RELEASE_IS_A_PERSONS with the successor in the bin (fourth
    verification of task 47f6a1d0, G2 and G3): the release guards do not
    skip a deleted successor, so a model that puts it in the bin cannot
    remove its edge or delete its predecessor, and restoring it brings back
    a task still held. A model may put the held task itself in the bin:
    deleting a task is not starting it."""
    ws = await _ws()
    worker = await ws.worker()
    agent = {**AGENT, "worker_id": str(worker)}
    pred, succ = await ws.task(), await ws.task()
    await ws.depends(pred, succ, DependencyType.FS)

    async def as_agent(write: Callable[[Any], Awaitable[object]]) -> str | None:
        try:
            async with ws.session(agent) as s:  # type: ignore[attr-defined]
                await write(s)
        except ConflictError as exc:
            return str(exc.code)
        return None

    async def soft_delete(s: Any, task: uuid.UUID) -> None:
        version = (
            await tasks_svc.get_task(s, org_id=ws.org, task_id=task, include_deleted=True)
        ).version
        await tasks_svc.soft_delete_task(
            s, org_id=ws.org, actor_id=ws.user, task_id=task, expected_version=version
        )

    assert await as_agent(lambda s: soft_delete(s, succ)) is None
    observed = {
        "remove_edge": await as_agent(
            lambda s: s.execute(delete(TaskDependency).where(TaskDependency.successor_id == succ))
        ),
        "delete_predecessor": await as_agent(lambda s: soft_delete(s, pred)),
    }
    assert observed == {
        "remove_edge": MessageCode.TASK_HOLD_RELEASE,
        "delete_predecessor": MessageCode.TASK_HOLD_RELEASE,
    }
    async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
        assert await readiness.holding_back(s, task_id=succ)


# ----- realignment (REALIGN_KEEPS_WAITING, REALIGN_NEVER_CLOSES) -------------


async def test_realignment_never_turns_a_waiting_task_into_a_started_one(
    _embedder: None,
) -> None:
    """REALIGN_KEEPS_WAITING and REALIGN_NEVER_CLOSES, together: a state of
    the same name that disagrees on whether work has started is not the
    same station, so a task in ``ready`` goes to the other workflow's
    initial state, not to its ``ready`` that is a working state; a task in
    ``working`` does not go to a ``working`` that awaits a start; and a
    state that does not close work never maps to one that does."""
    ws = await _ws()
    async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
        other = await wf_svc.create_workflow(
            s,
            org_id=ws.org,
            actor_id=ws.user,
            name=uuid.uuid4().hex[:8],
            states=[
                wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
                wf_svc.StateSpec(name="ready", ord=1, awaits_start=False),
                wf_svc.StateSpec(name="working", ord=2, awaits_start=True),
                wf_svc.StateSpec(name="checking", ord=3, checks_work=True),
                wf_svc.StateSpec(name="closed", ord=4, is_terminal=True),
            ],
            transitions=[
                ("queued", "ready"),
                ("ready", "working"),
                ("working", "checking"),
                ("checking", "closed"),
                ("ready", "closed"),
            ],
        )
        target = {st.name: st for st in await wf_svc.get_states(s, other.id)}
        mine = {
            st.name: st
            for st in (
                await s.execute(
                    select(WorkflowState).where(WorkflowState.id.in_(ws.states.values()))
                )
            ).scalars()
        }
        moved = {
            name: (await wf_svc.counterpart_state(s, mine[name], other.id)).name
            for name in ("queued", "ready", "working", "checking", "closed")
        }
    assert moved == {
        "queued": "queued",
        "ready": "queued",
        "working": "queued",
        "checking": "checking",
        "closed": "closed",
    }
    for name, into in moved.items():
        assert not (mine[name].awaits_start and not target[into].awaits_start), name
        assert mine[name].closes_work or not target[into].closes_work, name


# ----- the interchange document ----------------------------------------------


async def test_the_flag_survives_an_export_and_an_import(_embedder: None) -> None:
    """A workflow document carries ``awaits_start``, and a document that
    leaves it out reads as before the flag existed."""
    ws = await _ws()
    async with ws.session(PERSON) as s:  # type: ignore[attr-defined]
        wf_id = (
            await s.execute(
                select(WorkflowState.workflow_id).where(WorkflowState.id == ws.states["ready"])
            )
        ).scalar_one()
        doc = await wf_io.export_workflow(s, workflow_id=wf_id)
        assert {st.name: st.awaits_start for st in doc.states}["ready"] is True
        copy = await wf_io.import_as_new_workflow(
            s, org_id=ws.org, actor_id=ws.user, doc=doc, name=uuid.uuid4().hex[:8]
        )
        again = await wf_io.export_workflow(s, workflow_id=copy.id)
    assert wf_io.to_json(again)["states"] == wf_io.to_json(doc)["states"]
