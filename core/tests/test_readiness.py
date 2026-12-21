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
import itertools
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
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.task import Task
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.models.workflow import WorkflowState, WorkflowTransition
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import connections as conn_svc
from mycelium_core.services import dependencies as dep_svc
from mycelium_core.services import readiness
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import time_tracking as time_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.auth import signup
from mycelium_core.services.taxonomy import create_project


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
    s: AsyncSession,
    org: uuid.UUID,
    user: uuid.UUID,
    dep_type: DependencyType,
    *,
    project: uuid.UUID | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    """A dependency of ``dep_type`` between two new tasks; the predecessor
    in ``project`` when given, the successor in the default project."""
    pred = await tasks_svc.create_task(
        s,
        org_id=org,
        actor_id=user,
        title=f"before {dep_type}",
        tag_ids=[project] if project is not None else [],
    )
    succ = await tasks_svc.create_task(s, org_id=org, actor_id=user, title=f"after {dep_type}")
    await dep_svc.add_dependency(
        s,
        org_id=org,
        actor_id=user,
        predecessor_id=pred.id,
        successor_id=succ.id,
        type=dep_type,
        reason="the order of the work",
    )
    return pred.id, succ.id


#: The caller of the tests that track time: a person, since the server's own
#: caller (the default of ``tenant_session``) may not write time
#: (``time_tracking._writer``).
_PERSON = {"actor_kind": "human_api"}


async def _track(s: AsyncSession, org: uuid.UUID, user: uuid.UUID, task_id: uuid.UUID) -> None:
    """Ten minutes of time tracked on the task, which gives it an
    ``actual_start`` (``time_tracking._touch_actual_start``) and leaves its
    state alone: started, in Ready.sym's ``st p``, while still in its
    workflow's initial state."""
    await time_svc.add_manual_entry(
        s,
        org_id=org,
        actor_id=user,
        task_id=task_id,
        started_at=dt.datetime(2026, 1, 12, 9, 0, tzinfo=dt.UTC),
        duration_seconds=600,
    )


async def _born_finished(s: AsyncSession, org: uuid.UUID, user: uuid.UUID) -> uuid.UUID:
    """A project whose workflow's initial state is also its terminal one:
    ``noted`` (initial, terminal), ``doing`` to and from it, and ``filed``
    (terminal) after ``doing``.
    ``create_workflow`` accepts it, since there is one initial state and
    every state reaches a terminal one. A task created in the project is
    finished (``tm p``) and in its initial state (``iq p``) at once, the one
    case where Ready.sym's SS conjunct ``~tm p`` decides: the default
    workflow has no such state."""
    wid = (
        await wf_svc.create_workflow(
            s,
            org_id=org,
            actor_id=user,
            name=f"born-finished-{uuid.uuid4().hex[:8]}",
            states=[
                # Terminal without closing work: an initial state awaits a
                # start, and one that awaits a start never closes work
                # (docs/adr/0113). Finished is terminal, which is what
                # Ready.sym's ``tm`` reads.
                wf_svc.StateSpec(
                    name="noted", ord=0, is_initial=True, is_terminal=True, closes_work=False
                ),
                wf_svc.StateSpec(name="doing", ord=1),
                wf_svc.StateSpec(name="filed", ord=2, is_terminal=True),
            ],
            transitions=[("noted", "doing"), ("doing", "noted"), ("doing", "filed")],
        )
    ).id
    project = await create_project(s, org_id=org, actor_id=user, name=uuid.uuid4().hex[:8])
    version = (
        await s.execute(select(ProjectProfile.version).where(ProjectProfile.tag_id == project.id))
    ).scalar_one()
    await wf_svc.set_project_workflow(
        s,
        org_id=org,
        actor_id=user,
        project_tag_id=project.id,
        workflow_id=wid,
        expected_version=version,
    )
    return project.id


async def _flags(s: AsyncSession, task_id: uuid.UUID) -> tuple[bool, bool, bool]:
    """``(iq, tm, st)`` of the task, read from its row and its state's."""
    row = (
        await s.execute(
            select(WorkflowState.is_initial, WorkflowState.is_terminal, Task.actual_start)
            .join(Task, Task.state_id == WorkflowState.id)
            .where(Task.id == task_id)
        )
    ).one()
    return row[0], row[1], row[2] is not None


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
                c.wait is not None and c.wait.holding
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
    predecessor is not finished (the started case). Observed passing on
    2026-12-12 with SS ignoring ``actual_start`` (third verification of task
    afe570cd, mutant R3-SS-START): every predecessor here was started by a
    change of state, none by time tracked in its initial state. The tracked
    case was added and fails under that mutant. Observed passing on the same
    day with SS holding back a finished predecessor (fourth verification,
    R3-SS-TERMINAL): no predecessor was closed into a state that is also
    initial. The ``_born_finished`` case was added and fails under it."""
    org, user = await _workspace()
    async with tenant_session(str(org), str(user), **_PERSON) as s:
        pred, succ = await _pair(s, org, user, DependencyType.SS)
        await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=False))
        assert not await _blocked(s, org, succ), "started"
        await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=True))
        assert not await _blocked(s, org, succ), "started, then closed"
        await _soft_delete(s, org, user, pred)
        assert not await _blocked(s, org, succ), "closed, then deleted"

        # Started by the time tracked on it while still in its initial
        # state (``~st p`` false, ``iq p`` true): ready, and kept ready as
        # the predecessor then leaves the initial state, closes, is deleted.
        pred, succ = await _pair(s, org, user, DependencyType.SS)
        assert await _blocked(s, org, succ), "not started yet"
        await _track(s, org, user, pred)
        assert (
            await _state(s, pred, initial=True, terminal=False)
            == (await tasks_svc.get_task(s, org_id=org, task_id=pred)).state_id
        ), "time tracking leaves the state alone"
        assert not await _blocked(s, org, succ), "started by time tracking, in the initial state"
        await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=False))
        assert not await _blocked(s, org, succ), "tracked, then out of the initial state"
        await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=True))
        assert not await _blocked(s, org, succ), "tracked, then closed"
        await _soft_delete(s, org, user, pred)
        assert not await _blocked(s, org, succ), "tracked, closed, then deleted"

        # Closed into a state that is also its workflow's initial one
        # (``_born_finished``): out of ``noted`` into ``doing`` it is
        # started (``iq p`` false) and its successor ready; closing it back
        # into ``noted`` makes ``iq p`` and ``tm p`` true with no
        # ``actual_start``, and only ``~tm p`` keeps it ready.
        project = await _born_finished(s, org, user)
        pred = (
            await tasks_svc.create_task(
                s, org_id=org, actor_id=user, title="before", tag_ids=[project]
            )
        ).id
        succ = (await tasks_svc.create_task(s, org_id=org, actor_id=user, title="after")).id
        await dep_svc.add_dependency(
            s,
            org_id=org,
            actor_id=user,
            predecessor_id=pred,
            successor_id=succ,
            type=DependencyType.SS,
            reason="the order of the work",
        )
        await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=False))
        assert not await _blocked(s, org, succ), "started, out of the initial state"
        await _move(s, org, user, pred, await _state(s, pred, initial=True, terminal=True))
        assert await _flags(s, pred) == (True, True, False), "closed into the initial state"
        assert not await _blocked(s, org, succ), "started, then closed into the initial state"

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
    predecessor is in the initial state: the reopen lands elsewhere.

    Each case is run with the predecessor beside its successor and in a
    project on a workflow of its own: Ready.sym's rule has no project in it.
    Observed passing on 2026-12-12 with a ``held_back`` that ignores a
    predecessor in another project or another workflow (fifth verification
    of task afe570cd, F4 and F5): every predecessor here was beside its
    successor."""
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        for project in (None, await _reopenable(s, org, user)):
            where = "in another workflow" if project else "beside it"
            pred, succ = await _pair(s, org, user, DependencyType.FS, project=project)
            await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=False))
            await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=True))
            await _move(s, org, user, succ, await _state(s, succ, initial=False, terminal=False))
            assert not await _blocked(s, org, succ), where
            await _move(s, org, user, pred, await _reopened(s, pred))
            assert await _blocked(s, org, succ), f"reopened {where}, the successor started"

            pred, succ = await _pair(s, org, user, DependencyType.FS, project=project)
            await _soft_delete(s, org, user, pred)
            assert not await _blocked(s, org, succ), f"deleted {where}: holds nothing back"
            await _restore(s, org, user, pred)
            assert await _blocked(s, org, succ), f"restored {where}, not finished"


async def _reopenable(s: AsyncSession, org: uuid.UUID, user: uuid.UUID) -> uuid.UUID:
    """A project on a workflow of its own whose terminal state leads back
    to a working one: ``open`` (initial), ``working``, ``closed``
    (terminal), and ``closed`` to ``working``, a reopen."""
    wid = (
        await wf_svc.create_workflow(
            s,
            org_id=org,
            actor_id=user,
            name=f"reopenable-{uuid.uuid4().hex[:8]}",
            states=[
                wf_svc.StateSpec(name="open", ord=0, is_initial=True),
                wf_svc.StateSpec(name="working", ord=1),
                wf_svc.StateSpec(name="closed", ord=2, is_terminal=True),
            ],
            transitions=[("open", "working"), ("working", "closed"), ("closed", "working")],
        )
    ).id
    project = await create_project(s, org_id=org, actor_id=user, name=uuid.uuid4().hex[:8])
    version = (
        await s.execute(select(ProjectProfile.version).where(ProjectProfile.tag_id == project.id))
    ).scalar_one()
    await wf_svc.set_project_workflow(
        s,
        org_id=org,
        actor_id=user,
        project_tag_id=project.id,
        workflow_id=wid,
        expected_version=version,
    )
    return project.id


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
    *,
    classes: bool,
) -> None:
    """The graphs of the progress tests, through the services the code uses.

    A random graph over eight tasks (every pair tried in both directions, so
    the cycle check refuses some) whose tasks are then left in random
    states, deleted ones included, and some started by time tracked on them
    while still in their initial state; a ring of three open tasks whose
    closing edge must be refused; an open task whose only predecessor, by
    FS, is finished; one whose only predecessor, by FS, is deleted; one
    whose only predecessor, by SS, was started by time tracking in its
    initial state; one whose only predecessor, by SS, sits in a state both
    initial and terminal (``_born_finished``); and two open tasks whose only
    predecessor, open, is by FF for one and by SF for the other. Random
    pairs alone rarely close a cycle whose every task lacks a free
    predecessor elsewhere, and rarely leave an open successor whose every FS
    predecessor is finished, or deleted before it finished, or whose SS
    predecessor is started without having moved, or whose every predecessor
    is FF or SF and open; and the default workflow never has a state both
    initial and terminal: the fixed parts make sure the checks below meet
    every one of these cases, on every seed and whatever types the caller
    draws the random edges from. With ``classes``, one dependency of every
    class of :data:`_CLASSES` too (``_class_graph``): the classes do not
    depend on the seed, so one seed carries them, at about 25 seconds."""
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
                reason="the order of the work",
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
                reason="the order of the work",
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
        elif roll < 0.65:
            await _track(s, org, user, t)
    done, _after_done = await _pair(s, org, user, DependencyType.FS)
    await _move(s, org, user, done, await _state(s, done, initial=False, terminal=False))
    await _move(s, org, user, done, await _state(s, done, initial=False, terminal=True))
    gone, _after_gone = await _pair(s, org, user, DependencyType.FS)
    await _soft_delete(s, org, user, gone)
    tracked, _after_tracked = await _pair(s, org, user, DependencyType.SS)
    await _track(s, org, user, tracked)
    # Born finished: an SS predecessor in a state both initial and terminal,
    # not started. Only ``~tm p`` keeps it from holding its open successor
    # back. Observed passing on 2026-12-12, every seed, with that conjunct
    # removed from ``holds_back`` (fourth verification, R3-SS-TERMINAL):
    # the graph had no such state.
    born = (
        await tasks_svc.create_task(
            s,
            org_id=org,
            actor_id=user,
            title="born finished",
            tag_ids=[await _born_finished(s, org, user)],
        )
    ).id
    assert await _flags(s, born) == (True, True, False), "initial, finished, not started"
    after_born = (
        await tasks_svc.create_task(s, org_id=org, actor_id=user, title="after born finished")
    ).id
    await dep_svc.add_dependency(
        s,
        org_id=org,
        actor_id=user,
        predecessor_id=born,
        successor_id=after_born,
        type=DependencyType.SS,
        reason="the order of the work",
    )
    # An FF pair and an SF pair, both tasks open: neither holds anything
    # back. Observed on 2026-12-12 over seeds 1..10, with FF holding back
    # like FS (R3-FF-HOLDS), the random edges alone failed NO_DEADLOCK on 4
    # seeds of 10 and PROGRESS, whose random edges are FS and SS only, on
    # none; with SF holding back like FS, NO_DEADLOCK on 7 of 10.
    await _pair(s, org, user, DependencyType.FF)
    await _pair(s, org, user, DependencyType.SF)
    if classes:
        await _class_graph(s, org, user)


#: The classes of a dependency that Ready.sym's rule tells apart, and the
#: boundary the rule does not read (theory/README.md, Slice 3, "Classes"):
#: its type; the predecessor's ``(dl, tm, st, iq)``, every one of the sixteen
#: reachable (``st`` is written by time tracking only, so it is free of the
#: state; a state both initial and terminal exists in a workflow of its own;
#: any task can be deleted); and where the predecessor lives against its
#: successor: the same project, another project on the same workflow, or a
#: project on another workflow. ``_graph`` holds one dependency of each
#: (``_class_graph``), so a rule that reads anything of these the theorem
#: does not, or misses something it does, meets its case on every seed.
_TYPES = tuple(DependencyType)
_FLAGS = tuple(itertools.product((False, True), repeat=4))
_BOUNDARIES = ("same project", "other project", "other workflow")
_CLASSES = frozenset(itertools.product(_TYPES, _FLAGS, _BOUNDARIES))


async def _class_graph(s: AsyncSession, org: uuid.UUID, user: uuid.UUID) -> None:
    """One dependency for each class of :data:`_CLASSES`, through the
    services the code uses: a predecessor for each of the sixteen ``(dl, tm,
    st, iq)``, and out of it, for each type and boundary, a dependency to a
    successor of its own, open. A predecessor in a state both initial and
    terminal lives in a project on ``_born_finished``'s workflow, every other
    one in the workspace's default project; ``other project`` is a second
    project on the same workflow, ``other workflow`` a project on the other
    one. The successor is open in every class (in ``doing`` on the
    born-finished workflow, whose initial state is terminal), so the code's
    blocked set and Ready.sym's agree or disagree on it alone."""
    born = await _born_finished(s, org, user)
    born_too = (await create_project(s, org_id=org, actor_id=user, name=uuid.uuid4().hex[:8])).id
    version = (
        await s.execute(select(ProjectProfile.version).where(ProjectProfile.tag_id == born_too))
    ).scalar_one()
    born_wf = (
        await s.execute(select(ProjectProfile.workflow_id).where(ProjectProfile.tag_id == born))
    ).scalar_one()
    await wf_svc.set_project_workflow(
        s,
        org_id=org,
        actor_id=user,
        project_tag_id=born_too,
        workflow_id=born_wf,
        expected_version=version,
    )
    plain = (await create_project(s, org_id=org, actor_id=user, name=uuid.uuid4().hex[:8])).id
    # Where a successor goes, by the predecessor's home and the boundary.
    # ``None`` is the workspace's default project.
    homes: dict[bool, dict[str, uuid.UUID | None]] = {
        False: {"same project": None, "other project": plain, "other workflow": born},
        True: {"same project": born, "other project": born_too, "other workflow": None},
    }
    for dl, tm, st, iq in _FLAGS:
        on_born = iq and tm
        pred = (
            await tasks_svc.create_task(
                s,
                org_id=org,
                actor_id=user,
                title=f"class dl={dl} tm={tm} st={st} iq={iq}",
                tag_ids=[born] if on_born else [],
            )
        ).id
        if st:
            await _track(s, org, user, pred)
        if not iq:
            await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=False))
            if tm:
                await _move(s, org, user, pred, await _state(s, pred, initial=False, terminal=True))
        for dep_type, boundary in itertools.product(_TYPES, _BOUNDARIES):
            project = homes[on_born][boundary]
            succ = (
                await tasks_svc.create_task(
                    s,
                    org_id=org,
                    actor_id=user,
                    title=f"after {dep_type} {boundary}",
                    tag_ids=[project] if project is not None else [],
                )
            ).id
            if project in (born, born_too):
                await _move(
                    s, org, user, succ, await _state(s, succ, initial=False, terminal=False)
                )
            await dep_svc.add_dependency(
                s,
                org_id=org,
                actor_id=user,
                predecessor_id=pred,
                successor_id=succ,
                type=dep_type,
                reason="the order of the work",
            )
        if dl:
            await _soft_delete(s, org, user, pred)
        assert await _flags(s, pred) == (iq, tm, st), f"class dl={dl} tm={tm} st={st} iq={iq}"


class _Rows:
    """The state of every task of the workspace and every dependency, read
    from the rows, with Ready.sym's predicate written over them rather than
    taken from the code's SQL: ``dl`` deleted, ``tm`` in a terminal state,
    ``st`` has an ``actual_start``, ``iq`` in its workflow's initial state."""

    def __init__(
        self,
        tasks: list[tuple[uuid.UUID, bool, bool, bool, bool, uuid.UUID]],
        deps: list[tuple[uuid.UUID, uuid.UUID, DependencyType]],
        projects: dict[uuid.UUID, uuid.UUID],
    ) -> None:
        self.dl = {t: d for t, d, _tm, _st, _iq, _wf in tasks}
        self.tm = {t: tm for t, _d, tm, _st, _iq, _wf in tasks}
        self.st = {t: st for t, _d, _tm, st, _iq, _wf in tasks}
        self.iq = {t: iq for t, _d, _tm, _st, iq, _wf in tasks}
        self.workflow = {t: wf for t, _d, _tm, _st, _iq, wf in tasks}
        self.project = projects
        self.deps = deps

    def classes(self) -> set[tuple[DependencyType, tuple[bool, bool, bool, bool], str]]:
        """The class of every dependency (:data:`_CLASSES`), from the rows."""
        out = set()
        for p, q, kind in self.deps:
            if self.project[p] == self.project[q]:
                boundary = "same project"
            elif self.workflow[p] == self.workflow[q]:
                boundary = "other project"
            else:
                boundary = "other workflow"
            out.add((kind, (self.dl[p], self.tm[p], self.st[p], self.iq[p]), boundary))
        return out

    def holds(self, p: uuid.UUID, kind: DependencyType) -> bool:
        """``~dl p /\\ ((FS p t /\\ ~tm p) \\/ (SS p t /\\ ~st p /\\ iq p /\\ ~tm p))``
        for one dependency of ``kind`` out of ``p``."""
        return not self.dl[p] and (
            (kind == DependencyType.FS and not self.tm[p])
            or (kind == DependencyType.SS and not self.st[p] and self.iq[p] and not self.tm[p])
        )

    def holding_edges(self) -> set[tuple[uuid.UUID, uuid.UUID]]:
        return {(p, q) for p, q, kind in self.deps if self.holds(p, kind)}

    def open_(self) -> set[uuid.UUID]:
        return {t for t in self.dl if not self.dl[t] and not self.tm[t]}

    def started_in_initial_state(self) -> set[uuid.UUID]:
        return {t for t in self.dl if self.st[t] and self.iq[t] and not self.tm[t]}


async def _rows(s: AsyncSession, org: uuid.UUID) -> _Rows:
    tasks = await s.execute(
        select(
            Task.id,
            Task.deleted_at.is_not(None),
            WorkflowState.is_terminal,
            Task.actual_start.is_not(None),
            WorkflowState.is_initial,
            WorkflowState.workflow_id,
        )
        .join(WorkflowState, WorkflowState.id == Task.state_id)
        .where(Task.org_id == org)
    )
    deps = await s.execute(
        select(
            TaskDependency.predecessor_id,
            TaskDependency.successor_id,
            TaskDependency.type,
        ).where(TaskDependency.org_id == org)
    )
    projects = await s.execute(
        select(TaskTag.task_id, TaskTag.tag_id)
        .join(Tag, Tag.id == TaskTag.tag_id)
        .where(Tag.kind == TagKind.project, Tag.org_id == org)
    )
    return _Rows(
        list(tasks.tuples().all()), list(deps.tuples().all()), dict(projects.tuples().all())
    )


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
    code's blocked set is no longer the set the holding edges give.

    Observed passing on 2026-12-12, every seed, with SS ignoring
    ``actual_start`` (third verification of task afe570cd, mutant
    R3-SS-START): the edges were the code's own ``holds_back``, so the walk
    ran over whatever the code held back, and no predecessor was started
    without leaving its initial state. The edges the code holds back must
    now be those Ready.sym's rule gives from the rows (``_Rows``), and the
    graph carries predecessors started by time tracking in their initial
    state; with that break the test fails for every seed.

    Observed passing on 2026-12-12, every seed, with SS holding back a
    finished predecessor (fourth verification, R3-SS-TERMINAL), and with FF
    holding back like FS (R3-FF-HOLDS): the graph had no state both initial
    and terminal, and no FF edge at all. With the fixed born-finished SS
    predecessor and the fixed FF and SF pairs of ``_graph``, the test fails
    for every seed under each."""
    rng = random.Random(seed)  # noqa: S311 -- a seeded sequence of operations, not a secret
    org, user = await _workspace()
    async with tenant_session(str(org), str(user), **_PERSON) as s:
        await _graph(s, org, user, rng, [DependencyType.FS, DependencyType.SS], classes=seed == 1)
        open_ = await _open_tasks(s, org)
        holding = await _holding_edges(s, org)
        rows = await _rows(s, org)
        assert rows.open_() == open_
        assert rows.started_in_initial_state(), "no task started without leaving its initial state"
        if seed == 1:
            assert _CLASSES <= rows.classes(), f"classes missing: {_CLASSES - rows.classes()}"
        assert holding == rows.holding_edges(), "the code holds back what Ready.sym does not"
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
    theorem's predicate asks for a predecessor that is not deleted.

    Observed passing on 2026-12-12, every seed, with SS ignoring
    ``actual_start`` (third verification of task afe570cd, mutant
    R3-SS-START): the graph never held a predecessor started without
    leaving its initial state, the one case where ``~st p`` decides. The
    graph now carries one fixed and some random ones, started by time
    tracking; with that break the test fails for every seed.

    Observed passing on 2026-12-12, every seed, with SS holding back a
    finished predecessor (fourth verification, R3-SS-TERMINAL), and failing
    with FF holding back like FS (R3-FF-HOLDS) on seeds 2, 4, 9 and 10 of
    1..10 only, with SF holding back like FS on 7 of 10: the conjuncts were
    met only when a random edge happened to land on them. With the fixed
    born-finished SS predecessor and the fixed FF and SF pairs of
    ``_graph``, the test fails for every seed under each."""
    rng = random.Random(seed)  # noqa: S311 -- a seeded sequence of operations, not a secret
    org, user = await _workspace()
    async with tenant_session(str(org), str(user), **_PERSON) as s:
        await _graph(s, org, user, rng, list(DependencyType), classes=seed == 1)
        rows = await _rows(s, org)
        assert rows.started_in_initial_state(), "no task started without leaving its initial state"
        if seed == 1:
            assert _CLASSES <= rows.classes(), f"classes missing: {_CLASSES - rows.classes()}"
        held = {q for _p, q in rows.holding_edges()}
        open_ = rows.open_()
        blocked = await dep_svc.blocked_task_ids(s, org_id=org, node_ids=open_)
        assert blocked == open_ & held
        assert blocked, "the graph held nothing back: the walk below would check nothing"
        edges: dict[uuid.UUID, set[uuid.UUID]] = {}
        for p, q, kind in rows.deps:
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
