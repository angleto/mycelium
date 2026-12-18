"""When a dependency still holds its successor back: the one readiness rule.

A task can be started when none of its incoming dependencies holds it back.
By type (docs/adr/0004):

- FS (finish to start): held back until the predecessor is finished, that
  is in a terminal workflow state.
- SS (start to start): held back until the predecessor has started: it has
  an ``actual_start``, or it is in a state that does not await a start
  (``WorkflowState.awaits_start``, migration 0088). Before that flag it read
  "has left the initial state", which a state between ``todo`` and
  ``in_progress`` would have released.
- FF (finish to finish) and SF (start to finish) constrain when the
  successor may FINISH, never when it may start, so they never hold a start
  back.

The lag is not part of readiness. It is working time between two dates,
which is what the scheduler computes; readiness answers "may this be
started now", and a predecessor that is finished is finished whatever lag
the scheduler then places after it.

Every reader of "blocked" or "ready" goes through this module: the blocked
overlay and the advisory layer (through ``dependencies.blocked_task_ids``),
``task_pull``, the dispatch loop's admitted set, and the Connections panel.
Before 2026-11-26 the overlay held a task back on any non-terminal
predecessor whatever the type, while ``task_pull`` and the dispatch loop
did not look at dependencies at all.

What this does not cover: whether an FF or SF successor may be moved to a
finishing state while its predecessor is not there yet. That is a rule about
closing, not about starting, and nothing enforces it today.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import ColumnElement, and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from mycelium_core.errors import ConflictError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.dependency import DependencyType, TaskDependency
from mycelium_core.models.task import Task
from mycelium_core.models.workflow import WorkflowState


def holds_back(dependency: Any, predecessor: Any, predecessor_state: Any) -> ColumnElement[bool]:
    """SQL truth of "this dependency still holds its successor back".

    ``dependency`` is ``TaskDependency`` (or an alias of it), ``predecessor``
    an alias of ``Task`` joined on the predecessor id, and
    ``predecessor_state`` an alias of ``WorkflowState`` joined on the
    predecessor's state. The caller does the joins, so the same expression
    serves an EXISTS filter and a selected column.
    """
    return or_(
        and_(
            dependency.type == DependencyType.FS,
            predecessor_state.is_terminal.is_(False),
        ),
        and_(
            dependency.type == DependencyType.SS,
            predecessor.actual_start.is_(None),
            predecessor_state.awaits_start.is_(True),
            predecessor_state.is_terminal.is_(False),
        ),
    )


def held_back(task_id: Any) -> ColumnElement[bool]:
    """SQL truth of "some incoming dependency holds this task back".

    ``task_id`` is the column (or value) naming the successor, typically
    ``Task.id`` of the outer query. A predecessor that is soft-deleted holds
    nothing back: it is gone from every view, and a task waiting on it could
    never be started.
    """
    pred = aliased(Task)
    pred_state = aliased(WorkflowState)
    return exists(
        select(TaskDependency.id)
        .join(pred, pred.id == TaskDependency.predecessor_id)
        .join(pred_state, pred_state.id == pred.state_id)
        .where(
            TaskDependency.successor_id == task_id,
            pred.deleted_at.is_(None),
            holds_back(TaskDependency, pred, pred_state),
        )
    )


async def holding_back(session: AsyncSession, *, task_id: uuid.UUID) -> list[uuid.UUID]:
    """The predecessors whose dependency holds ``task_id`` back now, in id
    order. Empty when the task may be started."""
    pred = aliased(Task)
    pred_state = aliased(WorkflowState)
    rows = await session.execute(
        select(pred.id)
        .select_from(TaskDependency)
        .join(pred, pred.id == TaskDependency.predecessor_id)
        .join(pred_state, pred_state.id == pred.state_id)
        .where(
            TaskDependency.successor_id == task_id,
            pred.deleted_at.is_(None),
            holds_back(TaskDependency, pred, pred_state),
        )
        .order_by(pred.id)
    )
    return list(rows.scalars().all())


async def holding_back_by_task(
    session: AsyncSession, *, task_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[uuid.UUID]]:
    """For each of ``task_ids`` that a dependency holds back from starting,
    the predecessors holding it, in id order; a task absent from the answer
    is not held back. One query for any number of tasks, so a list reader
    pays once and not per row.

    Only a task in a state that awaits its start can be held back from
    starting: one already in work, in a checking station or closed has
    started, whatever its predecessors do (docs/adr/0113). The successor's
    flag is read here, in the same statement, rather than passed in by the
    caller, so a reader cannot answer from a state it loaded before a move.

    This is what a read of a task tells its reader, ahead of the
    ``task.held_back`` refusal of a start (task c0010da1): the same
    ``holds_back`` predicate, so the two cannot disagree."""
    if not task_ids:
        return {}
    succ = aliased(Task)
    succ_state = aliased(WorkflowState)
    pred = aliased(Task)
    pred_state = aliased(WorkflowState)
    rows = await session.execute(
        select(TaskDependency.successor_id, pred.id)
        .join(succ, succ.id == TaskDependency.successor_id)
        .join(succ_state, succ_state.id == succ.state_id)
        .join(pred, pred.id == TaskDependency.predecessor_id)
        .join(pred_state, pred_state.id == pred.state_id)
        .where(
            TaskDependency.successor_id.in_(set(task_ids)),
            succ_state.awaits_start.is_(True),
            pred.deleted_at.is_(None),
            holds_back(TaskDependency, pred, pred_state),
        )
        .order_by(TaskDependency.successor_id, pred.id)
    )
    out: dict[uuid.UUID, list[uuid.UUID]] = {}
    for succ_id, pred_id in rows.all():
        out.setdefault(succ_id, []).append(pred_id)
    return out


async def assert_may_start(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    from_state_id: uuid.UUID,
    into_state_id: uuid.UUID,
) -> None:
    """Refuse a model that starts a task a dependency holds back: a move into
    work (a state that neither awaits a start nor is terminal) from a state
    that is not work, one that awaits a start or a terminal one
    (docs/adr/0113, theory/Pull.sym, START_RESPECTS_READY). A terminal state
    counts: dropping a held-back task and then reopening it into work was a
    start in two moves (second verification of task 47f6a1d0, F1).

    This is the readable early answer, asked by ``tasks.set_state`` beside
    ``escalations.assert_not_waiting``. The rule itself is the trigger
    ``tasks_start_guard`` of migration 0088, which every door that writes
    ``tasks.state_id`` reaches, and whose refusal ``db._refusal_from_trigger``
    maps to this same one.

    A person is not stopped, as in docs/adr/0104. Holding a task is not
    starting it (docs/adr/0063), so ``acquire`` does not ask. A move into a
    terminal state is admitted: dropping a task is not starting it, and
    closing one is the close guard's question. A checking station neither
    awaits a start nor is terminal, so a model cannot pass a held-back task
    straight to verification either."""
    from mycelium_core.services import caller as caller_svc

    if from_state_id == into_state_id or not (await caller_svc.current(session)).is_model:
        return
    flags = {
        sid: (awaits, terminal)
        for sid, awaits, terminal in (
            await session.execute(
                select(
                    WorkflowState.id, WorkflowState.awaits_start, WorkflowState.is_terminal
                ).where(WorkflowState.id.in_({from_state_id, into_state_id}))
            )
        ).all()
    }
    from_awaits, from_terminal = flags.get(from_state_id, (False, False))
    into_awaits, into_terminal = flags.get(into_state_id, (False, False))
    if not (from_awaits or from_terminal) or into_awaits or into_terminal:
        return
    held = await holding_back(session, task_id=task_id)
    if held:
        raise ConflictError(MessageCode.TASK_HELD_BACK, predecessors=",".join(str(p) for p in held))
