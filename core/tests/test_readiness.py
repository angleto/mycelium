"""One readiness rule by dependency type, and every reader goes through it.

Before 2026-11-26 the blocked overlay held a task back on ANY non-terminal
predecessor, whatever the dependency type, while ``task_pull`` and the
dispatch loop's admitted set did not look at dependencies at all: an agent
could pull, or be dispatched on, a task whose finish-to-start predecessor
was still open. The rule now lives in ``services.readiness``:

- FS holds back until the predecessor is in a terminal state;
- SS holds back until the predecessor has started (an ``actual_start``, or
  out of the initial state);
- FF and SF never hold a start back;
- a soft-deleted predecessor holds nothing back.

The dispatch reader is covered in ``api/tests/test_dispatch_p5.py`` next to
the loop's other tests.

Observed failing, 2026-11-26, against the code before ``readiness`` existed:
every test here except the finish-to-start one (whose rule is unchanged),
and the dispatch test in ``test_dispatch_p5.py``.

The last four tests are those of theory/Ready.sym: progress never holds a
ready task back (``PROGRESS_KEEPS_READY``), a reopen or a restore holds it
back again (``REOPEN_HOLDS_BACK``), in an acyclic graph every open task
waits on an open task nothing holds back (``PROGRESS``), and so, with the
FS and SS dependencies, some work can always start (``NO_DEADLOCK``).
"""

from __future__ import annotations

import datetime as dt
import random
import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import DomainError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.dependency import DependencyType, TaskDependency
from mycelium_core.models.task import Task
from mycelium_core.models.workflow import WorkflowState, WorkflowTransition
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import connections as conn_svc
from mycelium_core.services import dependencies as dep_svc
from mycelium_core.services import readiness
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import signup


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _workspace() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="READY",
        )
    return r.org_id, r.user_id


async def _state(
    s: AsyncSession, task_id: uuid.UUID, *, initial: bool, terminal: bool
) -> uuid.UUID:
    """A state of the task's own workflow with the given flags."""
    task = (await s.execute(select(Task).where(Task.id == task_id))).scalar_one()
    own = (
        await s.execute(select(WorkflowState).where(WorkflowState.id == task.state_id))
    ).scalar_one()
    return (
        await s.execute(
            select(WorkflowState.id)
            .where(
                WorkflowState.workflow_id == own.workflow_id,
                WorkflowState.is_initial.is_(initial),
                WorkflowState.is_terminal.is_(terminal),
            )
            .order_by(WorkflowState.ord)
            .limit(1)
        )
    ).scalar_one()


async def _move(
    s: AsyncSession, org: uuid.UUID, user: uuid.UUID, task_id: uuid.UUID, state_id: uuid.UUID
) -> None:
    task = await tasks_svc.get_task(s, org_id=org, task_id=task_id)
    await tasks_svc.set_state(
        s,
        org_id=org,
        actor_id=user,
        task_id=task_id,
        expected_version=task.version,
        state_id=state_id,
    )


async def _pair(
    s: AsyncSession, org: uuid.UUID, user: uuid.UUID, dep_type: DependencyType
) -> tuple[uuid.UUID, uuid.UUID]:
    pred = await tasks_svc.create_task(s, org_id=org, actor_id=user, title=f"before {dep_type}")
    succ = await tasks_svc.create_task(s, org_id=org, actor_id=user, title=f"after {dep_type}")
    await dep_svc.add_dependency(
        s,
        org_id=org,
        actor_id=user,
        predecessor_id=pred.id,
        successor_id=succ.id,
        type=dep_type,
    )
    return pred.id, succ.id


async def _blocked(s: AsyncSession, org: uuid.UUID, task_id: uuid.UUID) -> bool:
    return task_id in await dep_svc.blocked_task_ids(s, org_id=org, node_ids={task_id})


async def test_finish_to_start_waits_for_a_terminal_predecessor() -> None:
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        pred, succ = await _pair(s, org, user, DependencyType.FS)
        assert await _blocked(s, org, succ)
        await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=False))
        assert await _blocked(s, org, succ), "started is not finished"
        await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=True))
        assert not await _blocked(s, org, succ)


async def test_start_to_start_waits_for_a_started_predecessor() -> None:
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        pred, succ = await _pair(s, org, user, DependencyType.SS)
        assert await _blocked(s, org, succ)
        await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=False))
        assert not await _blocked(s, org, succ)

        # Started through time tracking while still in the initial state.
        pred2, succ2 = await _pair(s, org, user, DependencyType.SS)
        assert await _blocked(s, org, succ2)
        await s.execute(
            update(Task)
            .where(Task.id == pred2)
            .values(actual_start=dt.datetime(2026, 1, 12, 9, 0, tzinfo=dt.UTC))
        )
        assert not await _blocked(s, org, succ2)


@pytest.mark.parametrize("dep_type", [DependencyType.FF, DependencyType.SF])
async def test_finish_constraints_never_hold_a_start_back(dep_type: DependencyType) -> None:
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        _pred, succ = await _pair(s, org, user, dep_type)
        assert not await _blocked(s, org, succ)


async def test_a_deleted_predecessor_holds_nothing_back() -> None:
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        pred, succ = await _pair(s, org, user, DependencyType.FS)
        assert await _blocked(s, org, succ)
        await s.execute(
            update(Task)
            .where(Task.id == pred)
            .values(deleted_at=dt.datetime(2026, 1, 12, 9, 0, tzinfo=dt.UTC))
        )
        assert not await _blocked(s, org, succ)


async def test_pulling_from_the_initial_state_skips_a_task_held_back() -> None:
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        pred, succ = await _pair(s, org, user, DependencyType.FS)
        initial = await _state(s, succ, initial=True, terminal=False)
        worker = (await workers_svc.open_worker(s, org_id=org, actor_id=user, label="ready")).id
        task, _lease = await leases_svc.pull(
            s, org_id=org, actor_id=user, state_id=initial, worker_id=worker
        )
        assert task.id == pred
        # The only other task in the station waits for the one just taken.
        with pytest.raises(NotFoundError) as exc:
            await leases_svc.pull(s, org_id=org, actor_id=user, state_id=initial, worker_id=worker)
        assert exc.value.code == MessageCode.LEASE_QUEUE_EMPTY


async def test_the_connections_panel_says_which_dependency_still_holds() -> None:
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        pred, succ = await _pair(s, org, user, DependencyType.FS)
        _p2, succ_ff = await _pair(s, org, user, DependencyType.FF)

        async def holding(task_id: uuid.UUID) -> list[bool]:
            listing = await conn_svc.list_connections(
                s, org_id=org, item=conn_svc.Item(kind=conn_svc.ItemKind.task, id=task_id)
            )
            return [
                bool(c.detail.get("holding"))
                for c in listing
                if c.relation is conn_svc.Relation.depends_on
            ]

        assert await holding(succ) == [True]
        assert await holding(succ_ff) == [False]
        await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=False))
        await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=True))
        assert await holding(succ) == [False]


async def _reopened(s: AsyncSession, task_id: uuid.UUID) -> uuid.UUID:
    """A state the default workflow leads to out of the task's terminal
    state: a reopen."""
    task = (await s.execute(select(Task).where(Task.id == task_id))).scalar_one()
    return (
        await s.execute(
            select(WorkflowTransition.to_state_id)
            .where(WorkflowTransition.from_state_id == task.state_id)
            .limit(1)
        )
    ).scalar_one()


async def _soft_delete(
    s: AsyncSession, org: uuid.UUID, user: uuid.UUID, task_id: uuid.UUID
) -> None:
    task = await tasks_svc.get_task(s, org_id=org, task_id=task_id)
    await tasks_svc.soft_delete_task(
        s, org_id=org, actor_id=user, task_id=task_id, expected_version=task.version
    )


async def _restore(s: AsyncSession, org: uuid.UUID, user: uuid.UUID, task_id: uuid.UUID) -> None:
    version = (await s.execute(select(Task.version).where(Task.id == task_id))).scalar_one()
    await tasks_svc.restore_task(
        s, org_id=org, actor_id=user, task_id=task_id, expected_version=version
    )


async def test_progress_of_a_predecessor_never_holds_a_ready_task_back() -> None:
    """Ready.sym, ``PROGRESS_KEEPS_READY``: once a task is ready, starting,
    closing or deleting a predecessor keeps it ready. Each step is applied to
    a task that is already ready, through the services the code uses.

    Observed failing on 2026-12-08 with SS holding back while the
    predecessor is not finished (the started case)."""
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        pred, succ = await _pair(s, org, user, DependencyType.SS)
        await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=False))
        assert not await _blocked(s, org, succ), "started"
        await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=True))
        assert not await _blocked(s, org, succ), "started, then closed"
        await _soft_delete(s, org, user, pred)
        assert not await _blocked(s, org, succ), "closed, then deleted"

        pred, succ = await _pair(s, org, user, DependencyType.FS)
        await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=False))
        await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=True))
        assert not await _blocked(s, org, succ), "closed"
        await _soft_delete(s, org, user, pred)
        assert not await _blocked(s, org, succ), "closed, then deleted"


async def test_a_reopened_or_restored_predecessor_holds_its_successor_back_again() -> None:
    """Ready.sym, ``REOPEN_HOLDS_BACK``: a reopened predecessor, or a
    restored one that is not finished, holds its FS successor back again,
    whatever state the successor itself has reached.

    Observed failing on 2026-12-08 with FS holding back only while the
    predecessor is in the initial state: the reopen lands elsewhere."""
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        pred, succ = await _pair(s, org, user, DependencyType.FS)
        await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=False))
        await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=True))
        await _move(s, org, user, succ, await _state(s, succ, initial=False, terminal=False))
        assert not await _blocked(s, org, succ)
        await _move(s, org, user, pred, await _reopened(s, pred))
        assert await _blocked(s, org, succ), "reopened, with the successor already started"

        pred, succ = await _pair(s, org, user, DependencyType.FS)
        await _soft_delete(s, org, user, pred)
        assert not await _blocked(s, org, succ), "a deleted predecessor holds nothing back"
        await _restore(s, org, user, pred)
        assert await _blocked(s, org, succ), "restored, not finished"


async def _open_tasks(s: AsyncSession, org: uuid.UUID) -> set[uuid.UUID]:
    rows = await s.execute(
        select(Task.id)
        .join(WorkflowState, WorkflowState.id == Task.state_id)
        .where(Task.org_id == org, Task.deleted_at.is_(None), WorkflowState.is_terminal.is_(False))
    )
    return set(rows.scalars().all())


async def _holding_edges(s: AsyncSession, org: uuid.UUID) -> set[tuple[uuid.UUID, uuid.UUID]]:
    """The dependencies that hold their successor back, by the code's own
    predicate (``readiness.holds_back``)."""
    pred = aliased(Task)
    pred_state = aliased(WorkflowState)
    rows = await s.execute(
        select(TaskDependency.predecessor_id, TaskDependency.successor_id)
        .join(pred, pred.id == TaskDependency.predecessor_id)
        .join(pred_state, pred_state.id == pred.state_id)
        .where(
            TaskDependency.org_id == org,
            pred.deleted_at.is_(None),
            readiness.holds_back(TaskDependency, pred, pred_state),
        )
    )
    return set(rows.tuples().all())


async def _graph(
    s: AsyncSession,
    org: uuid.UUID,
    user: uuid.UUID,
    rng: random.Random,
    types: list[DependencyType],
) -> None:
    """The graphs of the progress tests, through the services the code uses.

    A random graph over eight tasks (every pair tried in both directions, so
    the cycle check refuses some) whose tasks are then left in random
    states, deleted ones included; a ring of three open tasks whose closing
    edge must be refused; and an open task whose only predecessor, by FS, is
    finished. Random pairs alone rarely close a cycle whose every task lacks
    a free predecessor elsewhere, and rarely leave an open successor whose
    every FS predecessor is finished, or deleted before it finished: the
    fixed parts make sure the checks below meet all three."""
    ids = [
        (await tasks_svc.create_task(s, org_id=org, actor_id=user, title=f"t{i}")).id
        for i in range(8)
    ]
    for _ in range(24):
        p, q = rng.sample(ids, 2)
        try:
            await dep_svc.add_dependency(
                s,
                org_id=org,
                actor_id=user,
                predecessor_id=p,
                successor_id=q,
                type=rng.choice(types),
            )
        except DomainError:
            pass  # a cycle refused, or the pair already linked
    ring = [
        (await tasks_svc.create_task(s, org_id=org, actor_id=user, title=f"r{i}")).id
        for i in range(3)
    ]
    for i in range(3):
        try:
            await dep_svc.add_dependency(
                s,
                org_id=org,
                actor_id=user,
                predecessor_id=ring[i],
                successor_id=ring[(i + 1) % 3],
                type=DependencyType.FS,
            )
        except DomainError as exc:
            assert exc.code == MessageCode.DEPENDENCY_CYCLE
    for t in ids:
        roll = rng.random()
        if roll < 0.3:
            await _move(s, org, user, t, await _state(s, t, initial=False, terminal=False))
        elif roll < 0.45:
            await _move(s, org, user, t, await _state(s, t, initial=False, terminal=False))
            await _move(s, org, user, t, await _state(s, t, initial=False, terminal=True))
        elif roll < 0.5:
            await _soft_delete(s, org, user, t)
    done, _after_done = await _pair(s, org, user, DependencyType.FS)
    await _move(s, org, user, done, await _state(s, done, initial=False, terminal=False))
    await _move(s, org, user, done, await _state(s, done, initial=False, terminal=True))
    gone, _after_gone = await _pair(s, org, user, DependencyType.FS)
    await _soft_delete(s, org, user, gone)


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_every_open_task_waits_on_an_open_task_nothing_holds_back(seed: int) -> None:
    """Ready.sym, ``PROGRESS``: in the acyclic graph the services allow,
    every open task is either free or waits, through dependencies that hold
    it back, on an open task that nothing holds back (``_graph``).

    Observed on 2026-12-08 with the walk check in ``add_dependency``
    removed: the random graph alone still passed for every seed, because
    the cycles it closed always had a free predecessor somewhere; with the
    ring the test fails for every seed.

    Observed passing on 2026-12-11, every seed, with FS holding its
    successor back whatever the predecessor's state (second verification of
    task afe570cd): the walk took a finished predecessor for a free one,
    where the theorem asks for an open task. The walk now asks the free
    task to be open, and the graph carries an open task whose only
    predecessor is finished; with that break the test fails for every
    seed. Observed failing on the same day, every seed, with a deleted
    predecessor holding back (``held_back`` without ``deleted_at``): the
    code's blocked set is no longer the set the holding edges give."""
    rng = random.Random(seed)  # noqa: S311 -- a seeded sequence of operations, not a secret
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        await _graph(s, org, user, rng, [DependencyType.FS, DependencyType.SS])
        open_ = await _open_tasks(s, org)
        holding = await _holding_edges(s, org)
        held = {q for _p, q in holding}
        assert held & open_ == await dep_svc.blocked_task_ids(s, org_id=org, node_ids=open_)
        waits_on: dict[uuid.UUID, set[uuid.UUID]] = {}
        for p, q in holding:
            waits_on.setdefault(q, set()).add(p)
        assert open_ & held, "the graph held nothing back: the walk below would check nothing"
        for t in open_ & held:
            seen, frontier, free = {t}, [t], False
            while frontier and not free:
                v = frontier.pop()
                for p in waits_on.get(v, set()) - seen:
                    if p not in held and p in open_:
                        free = True
                    seen.add(p)
                    frontier.append(p)
            assert free, f"{t} waits on nothing that can start"


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_some_open_task_can_always_start_whatever_the_dependencies(seed: int) -> None:
    """Ready.sym, ``NO_DEADLOCK``: with the graph of FS and SS dependencies
    the services allow, every open task (not deleted, not finished) waits,
    through FS or SS dependencies, possibly on itself, on an open task that
    nothing holds back.

    Two halves, as the theorem has them. "Held back" is the theorem's
    predicate, computed here from the rows and not from the code's SQL: some
    predecessor not deleted, with FS and not finished, or with SS, not
    started, in its initial state and not finished. It must be what
    ``blocked_task_ids`` answers for every open task. Then, from each open
    task, a walk backwards over the FS and SS dependencies (whatever the
    state of the tasks it passes) must reach an open task the code does not
    hold back. FF and SF dependencies are in the graph too: they are not
    edges of the theorem's graph and hold nothing back.

    Observed failing on 2026-12-11, every seed, with FS holding its
    successor back whatever the predecessor's state (second verification of
    task afe570cd): the open task whose only predecessor is finished is held
    back, against the theorem's predicate, and reaches nothing that can
    start. Observed failing on the same day, every seed, with a deleted
    predecessor holding back (``held_back`` without ``deleted_at``): the
    theorem's predicate asks for a predecessor that is not deleted."""
    rng = random.Random(seed)  # noqa: S311 -- a seeded sequence of operations, not a secret
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        await _graph(s, org, user, rng, list(DependencyType))
        rows = await s.execute(
            select(
                Task.id,
                Task.deleted_at.is_not(None),
                WorkflowState.is_terminal,
                Task.actual_start.is_not(None),
                WorkflowState.is_initial,
            )
            .join(WorkflowState, WorkflowState.id == Task.state_id)
            .where(Task.org_id == org)
        )
        dl, tm, st, iq = {}, {}, {}, {}
        for tid, deleted, terminal, started, initial in rows.tuples().all():
            dl[tid], tm[tid], st[tid], iq[tid] = deleted, terminal, started, initial
        deps = (
            (
                await s.execute(
                    select(
                        TaskDependency.predecessor_id,
                        TaskDependency.successor_id,
                        TaskDependency.type,
                    ).where(TaskDependency.org_id == org)
                )
            )
            .tuples()
            .all()
        )

        def held_back(r: uuid.UUID) -> bool:
            return any(
                q == r
                and not dl[p]
                and (
                    (kind == DependencyType.FS and not tm[p])
                    or (kind == DependencyType.SS and not st[p] and iq[p] and not tm[p])
                )
                for p, q, kind in deps
            )

        open_ = {t for t in dl if not dl[t] and not tm[t]}
        blocked = await dep_svc.blocked_task_ids(s, org_id=org, node_ids=open_)
        assert blocked == {r for r in open_ if held_back(r)}
        assert blocked, "the graph held nothing back: the walk below would check nothing"
        edges: dict[uuid.UUID, set[uuid.UUID]] = {}
        for p, q, kind in deps:
            if kind in (DependencyType.FS, DependencyType.SS):
                edges.setdefault(q, set()).add(p)
        for t in open_:
            seen, frontier = {t}, [t]
            while frontier and not any(v in open_ and v not in blocked for v in seen):
                v = frontier.pop()
                for p in edges.get(v, set()) - seen:
                    seen.add(p)
                    frontier.append(p)
            assert any(v in open_ and v not in blocked for v in seen), (
                f"{t} waits on nothing that can start"
            )
