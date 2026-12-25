"""Why the queue hands a task to nobody, and so whether it hands it out: one
rule for the take and for every reader of the queue (task 34b9f3e4).

The queue (``task_leases.pull``) skips a task held by somebody, waiting for a
person or for another task and, for a model, one a person decided against or
one with no contract, and nothing said which: on 23 December 2026 an agent
read a project of 402 open tasks, 166 of them without a contract, and 22 of
the 34 it was sent to work on had none.
The task was refused at its take, or never came out of ``task_pull``. Each
reason is a clause here, the queue is their negation, and the same clauses
answer a row of a list, the task just created and the filter that lists the
tasks of one reason, so none of them can disagree with the take.

A create without a contract is not refused: an
idea is worth writing down before anybody can say what done means, and the
refusal would lose it (task 34b9f3e4 rejects it). Saying so at once is what was
missing.

What it does not cover: a take the hub refuses for a reason read at the take
itself (a spent budget, a worker that authored the round it would check).
Taking a task that waits for another is granted to who asks for it by its id
(docs/adr/0113): it is the queue that does not offer it, and the start that is
refused.
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import ColumnElement, and_, exists, false, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.models.task import Task
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import authorship, readiness
from mycelium_core.services import contracts as contracts_svc
from mycelium_core.services import escalations as escalations_svc
from mycelium_core.services import person_decisions as decisions_svc


class NotTakeable(enum.StrEnum):
    """Why the queue hands a task to no agent now."""

    #: Somebody holds it.
    held = "held"
    #: It asks a person for a decision, or only a person may close its round.
    waiting_for_person = "waiting_for_person"
    #: A person decided it is not to be done (``decided_against`` says when and
    #: why); a model takes it only to bring it to its close, by naming it.
    decided_against = "decided_against"
    #: A dependency holds its start back (``held_back_by`` names it).
    waiting_for_task = "waiting_for_task"
    #: Nobody wrote what done means, so no model may start it.
    contract_missing = "contract_missing"


def _flag(value: bool) -> ColumnElement[bool]:
    return true() if value else false()


def _held(now: dt.datetime | ColumnElement[dt.datetime]) -> ColumnElement[bool]:
    """Whether somebody is on the task, as a clause correlated on ``Task``.

    An expired lease nobody released does not hold it, which is why ``pull``
    must reclaim one before it inserts: the row is still in the unique index
    even though this clause has stopped seeing it."""
    return exists().where(
        TaskLease.task_id == Task.id,
        TaskLease.released_at.is_(None),
        TaskLease.expires_at > now,
    )


def _reasons(
    now: dt.datetime | ColumnElement[dt.datetime],
    *,
    starting: ColumnElement[bool],
    model_starts: ColumnElement[bool],
    model_checks: ColumnElement[bool],
) -> dict[NotTakeable, ColumnElement[bool]]:
    """Each reason as a clause on ``Task``, in the order they are said.

    ``starting``: taking the task starts the work, so a dependency counts.
    ``model_starts``: a model would start the work, which it does only where a
    contract says what done means (``contracts.ready``, theory/Pull.sym) and
    no person's decision against it stands. ``model_checks``: a model would be
    checking the work, and a round only a person may close is not for it
    (``authorship.round_needs_person``)."""
    return {
        NotTakeable.held: _held(now),
        NotTakeable.waiting_for_person: or_(
            escalations_svc.waiting(), and_(model_checks, authorship.round_needs_person())
        ),
        NotTakeable.decided_against: and_(model_starts, decisions_svc.decided()),
        NotTakeable.waiting_for_task: and_(starting, readiness.held_back(Task.id)),
        NotTakeable.contract_missing: and_(model_starts, ~contracts_svc.ready()),
    }


def _live() -> ColumnElement[bool]:
    return and_(Task.deleted_at.is_(None), Task.is_archived.is_(False))


def takeable(
    now: dt.datetime, *, starting: bool, model_starts: bool, model_checks: bool = False
) -> ColumnElement[bool]:
    """Whether the queue would hand this task out now, as a clause on
    ``Task``: live, and none of the reasons above. Read by
    ``task_leases.pull`` and by what a session is told at its start
    (``startup_context``)."""
    reasons = _reasons(
        now,
        starting=_flag(starting),
        model_starts=_flag(model_starts),
        model_checks=_flag(model_checks),
    )
    return and_(_live(), *(~reason for reason in reasons.values()))


def _for_a_model() -> dict[NotTakeable, ColumnElement[bool]]:
    """The reasons as they stand for a model, read from the state each task
    is in: clauses on ``Task`` joined to its ``WorkflowState``."""
    return _reasons(
        func.now(),
        starting=WorkflowState.awaits_start.is_(True),
        model_starts=WorkflowState.checks_work.is_(False),
        model_checks=WorkflowState.checks_work.is_(True),
    )


def _is(clause: ColumnElement[bool]) -> ColumnElement[bool]:
    """Whether an open task satisfies ``clause``, as a clause on ``Task`` for a
    query that does not read the task's state.

    The inner query reads ``Task`` itself, tied to nothing outside it: the
    reasons are subqueries of their own, and SQLAlchemy ties a subquery only
    to the query right around it. Written as an EXISTS over the state alone,
    one held task made every task read as held (seen in
    ``test_a_list_says_why_each_task_is_not_taken_and_the_queue_agrees``)."""
    return Task.id.in_(
        select(Task.id)
        .join(WorkflowState, WorkflowState.id == Task.state_id)
        .where(_live(), WorkflowState.is_terminal.is_(False), clause)
        .correlate(None)
    )


def is_not_takeable(reason: NotTakeable) -> ColumnElement[bool]:
    """Whether ``reason`` keeps the task from every model, as a clause on
    ``Task``: what a list of the tasks of one reason filters by."""
    return _is(_for_a_model()[reason])


def wants_a_contract() -> ColumnElement[bool]:
    """Whether a contract is what an agent could write for the task now, as a
    clause on ``Task``: it has none, nobody holds it, no person decided
    against it and it waits for no person, whose answer comes before any
    contract (the database refuses a model's revision until then,
    ``task_contract_revisions_waiting_guard``).
    One that waits for another task is among them: its contract can be written
    meanwhile."""
    reasons = _for_a_model()
    return _is(
        and_(
            reasons[NotTakeable.contract_missing],
            ~reasons[NotTakeable.held],
            ~reasons[NotTakeable.waiting_for_person],
            ~reasons[NotTakeable.decided_against],
        )
    )


async def why_not(
    session: AsyncSession, *, task_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[NotTakeable]]:
    """Why the queue hands each of these tasks to no model now, in one query.

    A task it would hand out is not in the answer, nor is one whose work has
    ended, or that is archived or in the trash: nobody is looking for those in
    the queue."""
    if not task_ids:
        return {}
    reasons = _for_a_model()
    columns: list[Any] = [clause.label(reason.value) for reason, clause in reasons.items()]
    rows = (
        await session.execute(
            select(Task.id, *columns)
            .join(WorkflowState, WorkflowState.id == Task.state_id)
            .where(Task.id.in_(list(task_ids)), _live(), WorkflowState.is_terminal.is_(False))
        )
    ).all()
    found = {
        row[0]: [r for r, holds in zip(reasons, row[1:], strict=True) if holds] for row in rows
    }
    return {task_id: why for task_id, why in found.items() if why}
