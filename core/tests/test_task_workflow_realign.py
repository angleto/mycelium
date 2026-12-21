"""A task whose effective workflow changes follows it (task e052b320).

A task's state must belong to its effective workflow, the project's
override or else the workspace default: ``set_state`` asks for a
transition of that workflow out of the current state, so a task left in a
state of another workflow can never move again. Three writes change a
task's effective workflow, and before the fix none of them touched the
state (theory/Workflow.sym, ``MOVE_BREAKS`` and ``SETPWF_BREAKS``; the
default is the same case for every project without an override):

- moving the task to another project;
- giving its project another workflow;
- making another workflow the default.

Each now puts the task in the counterpart state of the new workflow
(``workflow.counterpart_state``): the station of the same name, a terminal
state for finished work, else the initial state. Any state of the new
workflow keeps the invariant (``FSTEP_KEEPS``), and the counterpart is
always a state of the new workflow (``REALIGN_IN``); the choice keeps
finished work finished.

The rest of Workflow.sym is tested here too: a task is created in a state of
its project's workflow (Workflow.sym, ``CREATE_OK``); ``set_state`` refuses a
state of another workflow (``SETSTATE_KEEPS``); and a seeded sequence of every
operation from creation keeps every task in its workflow
(``EVERY_REACHABLE``).

Observed against the code before the fix: every test here fails on its
first assertion, the state still in the old workflow; the lease test fails
there too, before it reaches the lease.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import select

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.models.task import Task
from mycelium_core.models.task_lease import LeaseRelease, TaskLease
from mycelium_core.models.workflow import WorkflowState, WorkflowTransition
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.auth import signup
from mycelium_core.services.taxonomy import create_project

AGENT = {"actor_kind": "mcp_token", "actor_subject_id": str(uuid.uuid4())}
PERSON = {"actor_kind": "human_api"}


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


@dataclass
class _Ws:
    org: uuid.UUID
    user: uuid.UUID
    # Workflow id and state name -> state id, for the two workflows.
    a: uuid.UUID
    b: uuid.UUID
    sa: dict[str, uuid.UUID]
    sb: dict[str, uuid.UUID]

    def session(self, who: dict[str, str] = PERSON):  # type: ignore[no-untyped-def]
        return tenant_session(str(self.org), str(self.user), **who)  # type: ignore[arg-type]


async def _workflow(
    ws_org: uuid.UUID,
    ws_user: uuid.UUID,
    name: str,
    states: list[wf_svc.StateSpec],
    transitions: list[tuple[str, str]],
) -> tuple[uuid.UUID, dict[str, uuid.UUID]]:
    async with tenant_session(str(ws_org), str(ws_user), **PERSON) as s:  # type: ignore[arg-type]
        w = await wf_svc.create_workflow(
            s,
            org_id=ws_org,
            actor_id=ws_user,
            name=f"{name}-{uuid.uuid4().hex[:8]}",
            states=states,
            transitions=transitions,
        )
        rows = (
            (await s.execute(select(WorkflowState).where(WorkflowState.workflow_id == w.id)))
            .scalars()
            .all()
        )
    return w.id, {r.name: r.id for r in rows}


async def _workspace() -> _Ws:
    """Two workflows with no state in common: A, made the default, and B.
    They share the name ``working`` (one station in both) and differ
    elsewhere, so each rule of the counterpart is exercised."""
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="REALIGN",
        )
    a, sa = await _workflow(
        r.org_id,
        r.user_id,
        "a",
        [
            wf_svc.StateSpec(name="todo", ord=0, is_initial=True),
            wf_svc.StateSpec(name="working", ord=1),
            wf_svc.StateSpec(name="review", ord=2),
            wf_svc.StateSpec(name="done", ord=3, is_terminal=True),
        ],
        [("todo", "working"), ("working", "review"), ("review", "done")],
    )
    b, sb = await _workflow(
        r.org_id,
        r.user_id,
        "b",
        [
            wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
            wf_svc.StateSpec(name="working", ord=1),
            wf_svc.StateSpec(name="dropped", ord=2, is_terminal=True, closes_work=False),
            wf_svc.StateSpec(name="closed", ord=3, is_terminal=True),
        ],
        [("queued", "working"), ("working", "closed"), ("working", "dropped")],
    )
    async with tenant_session(str(r.org_id), str(r.user_id), **PERSON) as s:  # type: ignore[arg-type]
        await wf_svc.set_default_workflow(s, org_id=r.org_id, actor_id=r.user_id, workflow_id=a)
    return _Ws(r.org_id, r.user_id, a, b, sa, sb)


async def _project(ws: _Ws, workflow_id: uuid.UUID | None) -> uuid.UUID:
    async with ws.session() as s:
        p = await create_project(s, org_id=ws.org, actor_id=ws.user, name=uuid.uuid4().hex[:8])
    if workflow_id is not None:
        await _set_project_workflow(ws, p.id, workflow_id)
    return p.id


async def _set_project_workflow(ws: _Ws, project: uuid.UUID, workflow_id: uuid.UUID) -> None:
    async with ws.session() as s:
        version = (
            await s.execute(select(ProjectProfile.version).where(ProjectProfile.tag_id == project))
        ).scalar_one()
        await wf_svc.set_project_workflow(
            s,
            org_id=ws.org,
            actor_id=ws.user,
            project_tag_id=project,
            workflow_id=workflow_id,
            expected_version=version,
        )


async def _task(ws: _Ws, project: uuid.UUID, through: list[str]) -> uuid.UUID:
    """A task in ``project``, moved along ``through`` (state names of A)."""
    async with ws.session() as s:
        t = await tasks_svc.create_task(
            s, org_id=ws.org, actor_id=ws.user, title="t", tag_ids=[project]
        )
    for name in through:
        await _move(ws, t.id, ws.sa[name])
    return t.id


async def _move(ws: _Ws, task_id: uuid.UUID, state_id: uuid.UUID) -> int:
    async with ws.session() as s:
        t = await tasks_svc.get_task(s, org_id=ws.org, task_id=task_id)
        return await tasks_svc.set_state(
            s,
            org_id=ws.org,
            actor_id=ws.user,
            task_id=task_id,
            expected_version=t.version,
            state_id=state_id,
        )


async def _state(ws: _Ws, task_id: uuid.UUID) -> uuid.UUID:
    async with ws.session() as s:
        return (await tasks_svc.get_task(s, org_id=ws.org, task_id=task_id)).state_id


async def _move_to_project(ws: _Ws, task_id: uuid.UUID, project: uuid.UUID) -> None:
    async with ws.session() as s:
        await tasks_svc.attach_tag(
            s, org_id=ws.org, actor_id=ws.user, task_id=task_id, tag_id=project
        )


async def test_a_task_moved_to_a_project_with_another_workflow_can_still_move() -> None:
    """A task moved to a project with another workflow goes to the
    counterpart of its state there, and moves on from it.

    Workflow.sym, ``FSTEP_KEEPS``: observed failing on 2026-12-09 with
    ``realign_state`` returning at once, which is the code before task
    e052b320 (verification of task afe570cd)."""
    ws = await _workspace()
    home = await _project(ws, None)
    there = await _project(ws, ws.b)
    t = await _task(ws, home, ["working", "review"])

    await _move_to_project(ws, t, there)

    # No station named ``review`` in B and the work is not finished: the
    # initial state, from which B's transitions lead on.
    assert await _state(ws, t) == ws.sb["queued"]
    await _move(ws, t, ws.sb["working"])
    assert await _state(ws, t) == ws.sb["working"]
    async with ws.session() as s:
        row = (
            await s.execute(
                select(ActivityLog)
                .where(ActivityLog.entity_id == t, ActivityLog.action == "set_state")
                .order_by(ActivityLog.ts)
            )
        ).scalars()
        causes = [r.diff.get("cause") for r in row if r.diff]
    assert "project_moved" in causes


async def test_the_same_station_and_finished_work_keep_their_meaning() -> None:
    """Each branch of the counterpart lands in the new workflow
    (``REALIGN_IN``): the station of the same name, and a terminal state
    for finished work. The initial state is the first test's case."""
    ws = await _workspace()
    home = await _project(ws, None)
    there = await _project(ws, ws.b)
    working = await _task(ws, home, ["working"])
    done = await _task(ws, home, ["working", "review", "done"])

    await _move_to_project(ws, working, there)
    await _move_to_project(ws, done, there)

    assert await _state(ws, working) == ws.sb["working"]
    # Finished work stays finished: B's terminal state that agrees on
    # ``closes_work``, not ``dropped`` (lower ord, closes nothing) and not
    # the initial state.
    assert await _state(ws, done) == ws.sb["closed"]


async def test_a_project_given_another_workflow_takes_its_tasks_along() -> None:
    """A project given another workflow takes its tasks into it, and leaves
    the tasks of other projects where they were.

    Workflow.sym, ``FSTEP_KEEPS``: observed failing on 2026-12-09 with
    ``realign_state`` returning at once, which is the code before task
    e052b320 (verification of task afe570cd)."""
    ws = await _workspace()
    project = await _project(ws, None)
    elsewhere = await _project(ws, None)
    t = await _task(ws, project, ["working"])
    untouched = await _task(ws, elsewhere, ["working"])

    await _set_project_workflow(ws, project, ws.b)

    assert await _state(ws, t) == ws.sb["working"]
    await _move(ws, t, ws.sb["closed"])
    # A task of another project still follows the default.
    assert await _state(ws, untouched) == ws.sa["working"]


async def test_another_default_takes_along_the_tasks_of_projects_without_their_own() -> None:
    """Another default workflow takes along the tasks of every project
    without a workflow of its own, and leaves the others.

    Workflow.sym, ``FSTEP_KEEPS``: observed failing on 2026-12-09 with
    ``realign_state`` returning at once, which is the code before task
    e052b320 (verification of task afe570cd)."""
    ws = await _workspace()
    plain = await _project(ws, None)
    own = await _project(ws, ws.a)
    follows = await _task(ws, plain, ["working", "review"])
    keeps = await _task(ws, own, ["working", "review"])

    async with ws.session() as s:
        await wf_svc.set_default_workflow(s, org_id=ws.org, actor_id=ws.user, workflow_id=ws.b)

    assert await _state(ws, follows) == ws.sb["queued"]
    await _move(ws, follows, ws.sb["working"])
    # A project that chose A keeps A, and its tasks keep their state.
    assert await _state(ws, keeps) == ws.sa["review"]


async def test_the_change_ends_a_possession_without_putting_words_in_the_holders_mouth() -> None:
    """A lease is held for one state. The holder did not hand the task on,
    so the release is ``preempted``, not ``handoff``."""
    ws = await _workspace()
    home = await _project(ws, None)
    there = await _project(ws, ws.b)
    t = await _task(ws, home, ["working", "review"])
    async with ws.session(AGENT) as s:
        w = await workers_svc.open_worker(s, org_id=ws.org, actor_id=ws.user, label="holder")
        await leases_svc.acquire(s, org_id=ws.org, actor_id=ws.user, task_id=t, worker_id=w.id)

    await _move_to_project(ws, t, there)

    assert await _state(ws, t) == ws.sb["queued"]
    async with ws.session() as s:
        assert await leases_svc.live_lease(s, task_id=t) is None
        ended = (await s.execute(select(TaskLease).where(TaskLease.task_id == t))).scalar_one()
    assert ended.release_reason == LeaseRelease.preempted


async def test_a_realignment_that_reopens_starts_a_new_round() -> None:
    """A task whose work was closed in a state that is not final, moved by a
    change of workflow to one that has no such state, lands in the initial
    state: the work is open again, and a new round starts, as on any other
    reopen (docs/adr/0102). The authors of the closed round are not the
    authors of what comes next."""
    ws = await _workspace()
    c, sc = await _workflow(
        ws.org,
        ws.user,
        "c",
        [
            wf_svc.StateSpec(name="todo", ord=0, is_initial=True),
            wf_svc.StateSpec(name="shipped", ord=1, closes_work=True),
            wf_svc.StateSpec(name="archived", ord=2, is_terminal=True),
        ],
        [("todo", "shipped"), ("shipped", "archived")],
    )
    project = await _project(ws, c)
    async with ws.session() as s:
        t = await tasks_svc.create_task(
            s, org_id=ws.org, actor_id=ws.user, title="t", tag_ids=[project]
        )
    await _move(ws, t.id, sc["shipped"])

    await _set_project_workflow(ws, project, ws.b)

    async with ws.session() as s:
        after = await tasks_svc.get_task(s, org_id=ws.org, task_id=t.id)
    assert (after.state_id, after.work_round) == (ws.sb["queued"], 1)


async def test_a_task_is_created_in_the_initial_state_of_its_projects_workflow() -> None:
    """Workflow.sym, ``CREATE_OK``: creation puts the task in a state of its
    effective workflow, the project's own or else the default.

    Observed failing on 2026-12-08 with ``create_task`` reading the default
    workflow whatever the project: the task was realigned into B by the
    project tag, so only the assertion that no move was logged caught it."""
    ws = await _workspace()
    own = await _project(ws, ws.b)
    plain = await _project(ws, None)

    in_b = await _task(ws, own, [])
    in_a = await _task(ws, plain, [])

    assert await _state(ws, in_b) == ws.sb["queued"]
    assert await _state(ws, in_a) == ws.sa["todo"]
    # Created there, not realigned there afterwards: a realignment would
    # also land in B, so the final state alone would not tell the two apart.
    async with ws.session() as s:
        moves = (
            await s.execute(
                select(ActivityLog.id).where(
                    ActivityLog.entity_id.in_([in_a, in_b]), ActivityLog.action == "set_state"
                )
            )
        ).all()
    assert moves == []


async def test_set_state_refuses_a_state_of_another_workflow() -> None:
    """Workflow.sym, ``SETSTATE_KEEPS``: a move is accepted only into a
    state of the task's own workflow, so it never leaves it. A and B share
    the name ``working`` and not the state, so asking for A's is refused.

    Observed failing on 2026-12-08 with both guards of ``set_state`` removed
    (the state of the workflow, and the transition out of the current one).
    Either guard alone refuses this move."""
    ws = await _workspace()
    there = await _project(ws, ws.b)
    t = await _task(ws, there, [])

    with pytest.raises(DomainError) as refused:
        await _move(ws, t, ws.sa["working"])

    assert refused.value.code == MessageCode.TRANSITION_NOT_ALLOWED
    assert await _state(ws, t) == ws.sb["queued"]
    await _move(ws, t, ws.sb["working"])
    assert await _state(ws, t) == ws.sb["working"]


async def _every_task_in_its_workflow(ws: _Ws) -> list[uuid.UUID]:
    """The tasks whose state is not a state of their effective workflow."""
    out = []
    async with ws.session() as s:
        ids = (await s.execute(select(Task.id).where(Task.org_id == ws.org))).scalars().all()
        for task_id in ids:
            workflow = await wf_svc.effective_workflow_for_task(s, ws.org, task_id)
            task = await tasks_svc.get_task(s, org_id=ws.org, task_id=task_id)
            if not await wf_svc.state_in_workflow(s, workflow.id, task.state_id):
                out.append(task_id)
    return out


async def _next_states(ws: _Ws, task_id: uuid.UUID) -> list[uuid.UUID]:
    async with ws.session() as s:
        task = await tasks_svc.get_task(s, org_id=ws.org, task_id=task_id)
        return list(
            (
                await s.execute(
                    # Ordered, so that the seed chooses the same state on
                    # every run.
                    select(WorkflowTransition.to_state_id)
                    .join(WorkflowState, WorkflowState.id == WorkflowTransition.to_state_id)
                    .where(WorkflowTransition.from_state_id == task.state_id)
                    .order_by(WorkflowState.ord, WorkflowState.name)
                )
            )
            .scalars()
            .all()
        )


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_any_sequence_from_creation_keeps_every_task_in_its_workflow(seed: int) -> None:
    """Workflow.sym, ``EVERY_REACHABLE``: from creation, any sequence of the
    five operations (create, set the state, move to another project, give a
    project another workflow, make another workflow the default) leaves every
    task in a state of its effective workflow. The sequence is drawn from a
    seed, and the invariant is read after every step, for every task.

    Observed failing on 2026-12-08, for two of the three seeds, with
    ``realign_state`` leaving every state where it was."""
    rng = random.Random(seed)  # noqa: S311 -- a seeded sequence of operations, not a secret
    ws = await _workspace()
    projects = [await _project(ws, None), await _project(ws, ws.b), await _project(ws, None)]
    tasks = [await _task(ws, rng.choice(projects), [])]

    for _ in range(30):
        op = rng.choice(["create", "set", "set", "move", "project_workflow", "default"])
        if op == "create":
            tasks.append(await _task(ws, rng.choice(projects), []))
        elif op == "set":
            t = rng.choice(tasks)
            nxt = await _next_states(ws, t)
            if nxt:
                await _move(ws, t, rng.choice(nxt))
        elif op == "move":
            await _move_to_project(ws, rng.choice(tasks), rng.choice(projects))
        elif op == "project_workflow":
            await _set_project_workflow(ws, rng.choice(projects), rng.choice([ws.a, ws.b]))
        else:
            async with ws.session() as s:
                await wf_svc.set_default_workflow(
                    s, org_id=ws.org, actor_id=ws.user, workflow_id=rng.choice([ws.a, ws.b])
                )
        assert await _every_task_in_its_workflow(ws) == [], f"after {op}"
