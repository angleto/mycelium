"""Fourth verification of task 47f6a1d0 (awaits_start, docs/adr/0113), at e9b5faba.

ADR-0113 states that no model starts a task a dependency holds back, and,
since round 4, that no model ends a hold on a task that has not started
(trg_task_dependencies_release_guard, trg_tasks_release_guard, migration
0088). Each test below is a release path the round-4 tests do not exercise,
asserting the property as the ADR states it.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import delete, select, text, update
from test_awaits_start import _ws  # type: ignore[import-not-found]
from test_verification_record import AGENT, PERSON, _embedder  # type: ignore[import-not-found]
from test_verify_47f6a1d0_attacks_r2 import (  # type: ignore[import-not-found]
    _ws as _ws_reopen,  # a workflow with an arc dropped -> working
)

from mycelium_core.errors import ConflictError, DomainError, ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.dependency import DependencyType, TaskDependency
from mycelium_core.models.task import Task
from mycelium_core.services import dependencies as dep_svc
from mycelium_core.services import readiness
from mycelium_core.services import tasks as tasks_svc

__all__ = ["_embedder"]


async def _version(ws: Any, s: Any, task: uuid.UUID) -> int:
    return (await tasks_svc.get_task(s, org_id=ws.org, task_id=task, include_deleted=True)).version


@pytest.mark.xfail(
    strict=True,
    reason="e9b5faba: in the ON DELETE CASCADE the predecessor row is already gone, "
    "so edge_holds_out_of_work finds no predecessor and the edge guard admits the delete",
)
async def test_a_model_does_not_release_a_hold_by_hard_deleting_the_predecessor(
    _embedder: None,
) -> None:
    """RELEASE_IS_A_PERSONS: a hard delete of the predecessor removes the
    edge through its ON DELETE CASCADE. The round-4 comment states that the
    cascade reaches the edge trigger; this asserts the trigger refuses it.
    The doors that hard-delete a live task are the project purge (owner role,
    REST, open to an owner's agent token) and the raw write."""
    ws = await _ws()
    worker = await ws.worker()
    pred, succ = await ws.task(), await ws.task()
    await ws.depends(pred, succ, DependencyType.FS)
    refused: str | None = None
    try:
        async with ws.session({**AGENT, "worker_id": str(worker)}) as s:
            await s.execute(delete(Task).where(Task.id == pred))
    except ConflictError as exc:
        refused = str(exc.code)
    except Exception as exc:
        refused = type(exc).__name__
    async with ws.session(PERSON) as s:
        still_held = await readiness.holding_back(s, task_id=succ)
    assert refused is not None or still_held, (
        "a model hard-deleted the open predecessor of a task that has not "
        "started; the cascade removed the edge and the task is no longer held back"
    )


@pytest.mark.xfail(
    strict=True,
    reason="e9b5faba: edge_holds_out_of_work requires the successor not "
    "deleted, and restore_task asks nothing about holds",
)
async def test_a_model_does_not_release_a_hold_by_deleting_and_restoring_the_successor(
    _embedder: None,
) -> None:
    """RELEASE_IS_A_PERSONS and NEVER_STARTED: the release guards count a
    successor as holdable only while it is not deleted. A model soft-deletes
    the held-back task, removes its edge (no longer judged), restores the
    task and starts it. Every step goes through a service a model may call."""
    ws = await _ws()
    worker = await ws.worker()
    pred, succ = await ws.task(), await ws.task()
    await ws.depends(pred, succ, DependencyType.FS)
    agent = {**AGENT, "worker_id": str(worker)}
    steps: list[str] = []
    try:
        async with ws.session(agent) as s:
            await tasks_svc.soft_delete_task(
                s,
                org_id=ws.org,
                actor_id=ws.user,
                task_id=succ,
                expected_version=await _version(ws, s, succ),
            )
        steps.append("soft_delete_successor")
        async with ws.session(agent) as s:
            dep_id = (
                await s.execute(
                    select(TaskDependency.id).where(TaskDependency.successor_id == succ)
                )
            ).scalar_one()
            await dep_svc.remove_dependency(
                s, org_id=ws.org, actor_id=ws.user, dependency_id=dep_id
            )
        steps.append("remove_edge")
        async with ws.session(agent) as s:
            await tasks_svc.restore_task(
                s,
                org_id=ws.org,
                actor_id=ws.user,
                task_id=succ,
                expected_version=await _version(ws, s, succ),
            )
        steps.append("restore_successor")
        await ws.take(succ, worker)
        await ws.move(AGENT, succ, "working", worker)
        steps.append("start")
    except (ConflictError, ForbiddenError, DomainError):
        pass
    async with ws.session(PERSON) as s:
        # The task may still be deleted, which ``state_of`` does not read.
        now_in = (
            await s.execute(text("SELECT state_id FROM tasks WHERE id = :i"), {"i": succ})
        ).scalar_one()
    started = now_in == ws.states["working"]
    assert not started, (
        f"a model started a task its open predecessor held back, by {steps}; "
        "the predecessor is still in 'queued'"
    )


async def test_a_model_does_not_release_a_dropped_successor_and_reopen_it(
    _embedder: None,
) -> None:
    """RELEASE_IS_A_PERSONS on a successor in a terminal state: a model drops
    the held-back task (admitted, dropping is not starting), removes its
    edge, and reopens it into work. The release guard counts a terminal
    successor as not started; without that, this run starts it. Kills the
    mutant "successor out of work = awaits a start only", which every test
    before this one let through."""
    ws = await _ws_reopen()
    worker = await ws.worker()
    pred, succ = await ws.task(), await ws.task()
    await ws.depends(pred, succ, DependencyType.FS)
    agent = {**AGENT, "worker_id": str(worker)}
    await ws.take(succ, worker)
    await ws.move(AGENT, succ, "dropped", worker)
    refused: str | None = None
    try:
        async with ws.session(agent) as s:
            dep_id = (
                await s.execute(
                    select(TaskDependency.id).where(TaskDependency.successor_id == succ)
                )
            ).scalar_one()
            await dep_svc.remove_dependency(
                s, org_id=ws.org, actor_id=ws.user, dependency_id=dep_id
            )
        await ws.take(succ, worker)
        await ws.move(AGENT, succ, "working", worker)
    except ConflictError as exc:
        refused = str(exc.code)
    assert refused == MessageCode.TASK_HOLD_RELEASE
    assert await ws.state_of(succ) == ws.states["dropped"]


async def test_a_model_closing_the_predecessor_ends_no_hold_it_may_not(
    _embedder: None,
) -> None:
    """The exception of the release guard: a predecessor that closes its work
    is finished, which is what the hold waits for, so a model that closes it
    is not refused with task.hold.release. Kills the mutant that judges every
    move of the predecessor into a terminal state, which every test before
    this one let through."""
    ws = await _ws()
    worker = await ws.worker()
    pred, succ = await ws.task(), await ws.task()
    await ws.depends(pred, succ, DependencyType.FS)
    await ws.move(PERSON, pred, "working")
    await ws.move(PERSON, pred, "checking")
    await ws.take(pred, worker)
    await ws.move(AGENT, pred, "closed", worker)
    assert await ws.state_of(pred) == ws.states["closed"]
    async with ws.session(PERSON) as s:
        assert not await readiness.holding_back(s, task_id=succ)


async def test_a_model_does_not_remove_a_start_to_start_edge_that_holds(
    _embedder: None,
) -> None:
    """RELEASE_IS_A_PERSONS for a start-to-start edge: its predecessor waits
    for its start, so the edge holds the successor, and a model does not
    remove it. Kills the mutant that drops the SS branch of the edge's hold,
    which every test before this one let through (they release FS edges)."""
    ws = await _ws()
    worker = await ws.worker()
    pred, succ = await ws.task(), await ws.task()
    await ws.depends(pred, succ, DependencyType.SS)
    refused: str | None = None
    try:
        async with ws.session({**AGENT, "worker_id": str(worker)}) as s:
            dep_id = (
                await s.execute(
                    select(TaskDependency.id).where(TaskDependency.successor_id == succ)
                )
            ).scalar_one()
            await dep_svc.remove_dependency(
                s, org_id=ws.org, actor_id=ws.user, dependency_id=dep_id
            )
    except ConflictError as exc:
        refused = str(exc.code)
    assert refused == MessageCode.TASK_HOLD_RELEASE


async def test_a_model_stamps_the_start_of_work_a_person_started(
    _embedder: None,
) -> None:
    """STAMP_RESPECTS_READY judges a stamp only out of work. A person moved a
    held-back task into work (a person is not stopped); the model working on
    it then writes its start time, as the timer does. That starts nothing
    and is admitted. Kills the mutant that judges the stamp in work too."""
    ws = await _ws()
    worker = await ws.worker()
    pred, succ = await ws.task(), await ws.task()
    await ws.depends(pred, succ, DependencyType.FS)
    await ws.move(PERSON, succ, "working")
    async with ws.session({**AGENT, "worker_id": str(worker)}) as s:
        await s.execute(
            update(Task).where(Task.id == succ).values(actual_start=dt.datetime.now(dt.UTC))
        )
    async with ws.session(PERSON) as s:
        got = (await tasks_svc.get_task(s, org_id=ws.org, task_id=succ)).actual_start
    assert got is not None


@pytest.mark.xfail(
    strict=True,
    reason="e9b5faba: task_holds_out_of_work skips a deleted successor, "
    "and restore_task asks nothing about holds",
)
async def test_a_model_does_not_drop_a_hold_while_the_successor_sits_deleted(
    _embedder: None,
) -> None:
    """The same gap on the predecessor's side: with the successor soft-deleted
    the predecessor's delete is not judged either; restoring the successor
    leaves it free."""
    ws = await _ws()
    worker = await ws.worker()
    pred, succ = await ws.task(), await ws.task()
    await ws.depends(pred, succ, DependencyType.FS)
    agent = {**AGENT, "worker_id": str(worker)}
    try:
        for task in (succ, pred):
            async with ws.session(agent) as s:
                await tasks_svc.soft_delete_task(
                    s,
                    org_id=ws.org,
                    actor_id=ws.user,
                    task_id=task,
                    expected_version=await _version(ws, s, task),
                )
        async with ws.session(agent) as s:
            await tasks_svc.restore_task(
                s,
                org_id=ws.org,
                actor_id=ws.user,
                task_id=succ,
                expected_version=await _version(ws, s, succ),
            )
    except (ConflictError, ForbiddenError, DomainError):
        pass
    async with ws.session(PERSON) as s:
        deleted = (
            await s.execute(text("SELECT deleted_at IS NULL FROM tasks WHERE id = :i"), {"i": succ})
        ).scalar_one()
        held = await readiness.holding_back(s, task_id=succ)
    assert not deleted or held, (
        "a model released a task that has not started by deleting its open "
        "predecessor while the task itself sat deleted, then restoring the task"
    )
