"""Who authored the work of a task's round, and which rounds no model may
close: the one statement of it, read by the lease (the queue and the close,
``task_leases``), by the record of a check (``verifications``), by the
escalation that tells the person (``escalations``) and by the contract, which
refuses an author's revision after the detach (``contracts``).

It lives apart from ``task_leases`` so each of them can read it without
importing the others: it depends on the models alone.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import (
    ColumnElement,
    Select,
    SQLColumnExpression,
    and_,
    column,
    exists,
    or_,
    select,
    table,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.models.task import Task
from mycelium_core.models.task_move import TaskMove
from mycelium_core.services import caller as caller_svc


def round_author(worker_id: uuid.UUID | SQLColumnExpression[uuid.UUID]) -> ColumnElement[bool]:
    """Whether ``worker_id`` is an author of the work of the task's current
    round, as a clause correlated on ``Task``. The one statement of who may
    not check the work, read by the close (``task_leases.assert_may_close``), by
    the queue (``task_leases.pull``) and by the record of a verification, which
    passes a column to list the authors (``verifications.round_authors``),
    so the three cannot disagree about it.

    Every fact it reads is a row of ``task_moves``, which the application
    may insert and read but never update or delete (migration 0060): a
    possession taken (``kind`` ``take``, written by the insert of the
    lease), a change of state (``move``) and a handoff (``handoff``), for
    the task's round, ``Task.work_round``, and the handoff for its state,
    ``Task.state_id``. The clause is monotone in those rows, and the round
    moves by one only with a reopen, for every session (trigger
    ``tasks_round_only_on_reopen``, migration 0063), so no write the
    application can make takes an author away: a lease deleted or rewritten
    leaves its take, nothing clears a handoff, and the round does not move
    past its authors (tenth verification of task b871a510: one UPDATE of the
    handoff column and two DELETEs erased an author; eleventh: one UPDATE of
    the round). A change of state is a move like any other, recorded by the
    database whoever makes it; it can leave a handoff into another station
    behind, which is the station's rule, not an erasure: the worker's
    possession outside a station is a take of the round all the same.

    An author is a worker that held the task in a state that is not a
    checking station during the current round (``Task.work_round``, which a
    reopen moves on), or that handed it, in this round, into the station it
    is in now. Holding it in a station is checking,
    not authoring: a checker that sent the work back is not its author, and
    may check the rework. Holding it anywhere else is: a worker that took a
    task from the queue, did it and saw a person move it into the station
    is its author all the same, which is the hole the handoff requirement
    was closing before this replaced it.

    A model no longer takes a task without a worker (``task_leases._admit``), but leases
    taken that way are on record, and one makes an author of every worker
    of its PRINCIPAL: the identity the lease was taken as
    (``holder_identity_id``), which is the assistant's for an assistant's
    token and the person's for any other token, against the identity the
    closing worker was opened as (``opened_by_identity_id``). Not the token:
    a token is rotated, revoked and reissued (an assistant's secret, a
    person's CLI login after a logout), and each time the new credential was
    a stranger to the round and closed its own work (found by the first,
    second and third verifications of task b871a510). The principal is
    coarser than the session, so every session of that assistant or person
    is an author of that round: the work cannot be told apart by session
    once it was done with none. A person's own lease, taken with no token,
    is a person's work and makes no worker an author.

    A model's move of the task out of a state that was not a checking
    station is work too (``TaskMove``, ``task_leases.arm_move``): a dispatched run
    and a Telegram turn move a task they do not hold, and the leases alone
    made nobody the author of that work (fifth verification of task
    b871a510). A move under a worker makes that worker an author; a move
    with no worker makes an author of every worker of its principal, as a
    lease with no worker does. So does a move under a worker the server
    minted for the execution (``agent_workers.mint_hosted``): that worker
    names the run or the turn, and nobody can close anything as it, so the
    work it did is attributed to the principal the execution acted for as
    well, or an assistant's own session would close what its dispatched run
    did (verification of task 06283377, once the run's move named its
    worker). A person's move is the person's work, and makes no worker an
    author.

    A move by a model whose principal nobody named makes no worker an
    author: its work cannot be told apart from anybody's, and naming every
    worker of the workspace told a checker that never saw the task that it
    had authored it, and recorded it so (sixth verification). Such a round
    is :func:`round_needs_person` instead: no model closes it.

    What it cannot see: work done without taking the task and without
    moving it. The same model behind a second worker is not seen either
    (docs/adr/0102)."""
    # Whether the task was held in a station is what was true when it was
    # taken (``TaskLease.in_station``, copied to the take's
    # ``from_station``), not what the state is now: a person flagging a
    # working state as a station later must not turn the work done in it
    # into checking.
    closer = aliased(AgentWorker, name="closer")
    # Correlated on everything but the alias: given a column (the list of
    # authors), the worker it names is the outer query's row.
    closer_identity = (
        select(closer.opened_by_identity_id)
        .where(closer.id == worker_id)
        .correlate_except(closer)
        .scalar_subquery()
    )
    # A row whose work is its principal's: taken or moved with no worker, or
    # under the worker a hosted execution was minted, which is nobody's
    # session to close as.
    hosted = aliased(AgentWorker, name="hosted_mover")
    principals_work = and_(
        or_(
            TaskMove.worker_id.is_(None),
            exists().where(hosted.id == TaskMove.worker_id, hosted.hosted_kind.is_not(None)),
        ),
        TaskMove.principal_identity_id == closer_identity,
    )
    # A take names a principal only for a lease taken with a token (the
    # trigger that writes it): a person's own lease is the person's work.
    held_in_this_round = exists().where(
        and_(
            TaskMove.task_id == Task.id,
            TaskMove.kind == "take",
            TaskMove.work_round == Task.work_round,
            TaskMove.from_station.is_(False),
            or_(TaskMove.worker_id == worker_id, principals_work),
        )
    )
    moved_in_this_round = exists().where(
        and_(
            TaskMove.task_id == Task.id,
            TaskMove.kind == "move",
            TaskMove.work_round == Task.work_round,
            TaskMove.from_station.is_(False),
            TaskMove.mover_class.in_(_MODEL_CLASSES),
            or_(TaskMove.worker_id == worker_id, principals_work),
        )
    )
    # Every handoff into the station the task is in, in this round, not
    # only the last move: a predicate that read "the last move" would let
    # an appended row take an author away.
    handed_over_in_this_round = handed_over_into_station().where(TaskMove.worker_id == worker_id)
    return or_(
        handed_over_in_this_round.exists(),
        held_in_this_round,
        moved_in_this_round,
    )


async def rounds_authored_by(
    session: AsyncSession, *, identity_id: uuid.UUID, task_ids: Sequence[uuid.UUID]
) -> set[uuid.UUID]:
    """Those of ``task_ids`` whose current round a worker of ``identity_id``
    authored, by :func:`round_author`.

    Coarser than the queue, which excludes the asking worker alone: for a
    reader that has no worker yet. Asked of the workers that moved or held
    one of the tasks, and of one worker of the identity besides, which
    stands for what was done with no worker and is its principal's; asking
    it of every worker the identity ever opened would give the same answer
    at a cost that grows with its history. What it does not see: such work
    of an identity that never opened a worker."""
    if not task_ids:
        return set()
    movers = select(TaskMove.worker_id).where(
        TaskMove.task_id.in_(task_ids), TaskMove.worker_id.is_not(None)
    )
    workers = (
        (
            await session.execute(
                select(AgentWorker.id).where(
                    AgentWorker.opened_by_identity_id == identity_id, AgentWorker.id.in_(movers)
                )
            )
        )
        .scalars()
        .all()
    )
    anyone = (
        await session.execute(
            select(AgentWorker.id).where(AgentWorker.opened_by_identity_id == identity_id).limit(1)
        )
    ).scalar_one_or_none()
    if anyone is None:
        return set()
    return set(
        (
            await session.execute(
                select(Task.id)
                .select_from(Task)
                .join(AgentWorker, AgentWorker.org_id == Task.org_id)
                .where(
                    Task.id.in_(task_ids),
                    AgentWorker.id.in_({*workers, anyone}),
                    round_author(AgentWorker.id),
                )
            )
        )
        .scalars()
        .all()
    )


def handed_over_into_station() -> Select[tuple[uuid.UUID | None]]:
    """The workers that handed the task, in its current round, into the
    checking station it is in now, as a query correlated on ``Task``
    (``TaskMove.kind`` ``handoff``). Read by :func:`round_author` and by the
    close, which names one in its record."""
    return select(TaskMove.worker_id).where(
        TaskMove.task_id == Task.id,
        TaskMove.kind == "handoff",
        TaskMove.work_round == Task.work_round,
        TaskMove.into_state_id == Task.state_id,
    )


# The classes whose moves are work a worker may author (``caller.is_model``).
_MODEL_CLASSES = (caller_svc.CallerClass.agent.value, caller_svc.CallerClass.mediated.value)


# The rounds, per task, that only a person may close (migration 0075): a
# view, so not a mapped model.
_ROUNDS_NEEDING_PERSON = table(
    "task_rounds_needing_person", column("task_id"), column("work_round")
)


def round_needs_person() -> ColumnElement[bool]:
    """Whether only a person may close the task's current round, as a clause
    correlated on ``Task``: a model whose principal nobody could name moved
    it out of a state that was not a checking station in this round, with no
    worker. Its work is nobody's the server can tell apart, so no model can
    be shown not to be its author. Read by the close
    (``task_leases.assert_may_close``, ``task.close_needs_person``), by the queue
    (``task_leases.pull``), by the escalation that tells the person
    (``escalations.waiting_for_a_person``), by the trigger that keeps a
    model from deleting or archiving such a task (migration 0062) and by
    the record of a check
    (``verifications.round_authors``)."""
    # One definition, in the database: the view ``task_rounds_needing_person``
    # (migration 0075), which the trigger on ``tasks`` reads too, through
    # ``task_round_needs_person``. So the queue, the close and the refusal to
    # hide such a round cannot disagree about which round it is. Joined here
    # rather than called through that function: a function the planner does
    # not inline is evaluated task by task, and listing what waits for a
    # person scanned the whole workspace that way (about 490 ms at 20,000
    # tasks, task c3e6584f). As a correlated EXISTS the planner turns it
    # into a semi-join that reads only the moves of a partial index.
    return exists().where(
        _ROUNDS_NEEDING_PERSON.c.task_id == Task.id,
        _ROUNDS_NEEDING_PERSON.c.work_round == Task.work_round,
    )
