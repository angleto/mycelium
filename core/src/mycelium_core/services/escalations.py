"""A task returned to a person as a decision (task f17b0650, docs/adr/0104).

Four things send a task back to a person, typed here rather than written in
a prompt, so the server counts and an agent cannot talk itself past them:

- ``rounds``: the work was sent back from a checking station as many times
  as the task's workflow allows (``escalate_after_failures``) since the task
  last came back (:func:`after_check`);
- ``spec``: a check sent the work back with cause ``spec``, the acceptance
  being ambiguous or contradictory (:func:`after_check`);
- ``budget``: what the task's possessions cost reached its budget
  (:func:`after_spend`, read after every move and release that ends one);
- ``scope``: an agent would cut, split or drop the task without a person's
  written decision, and says so (:func:`escalate`).

An escalation is one reason. Several may be open together, one per reason,
and resolving one leaves the others open: a person answering one question
does not answer another (seventh verification of task f17b0650).

While an escalation is open no model moves the task, takes it, or is
handed it by the queue (:func:`assert_not_waiting`, :func:`waiting`). Its
question is a decision request (``decision_requests``, docs/adr/0122): the
agent that escalates writes it, with options and a recommendation, and where
no agent does (a spent budget, a send-back by a person or by a change of
workflow) the server writes its own (:func:`_servers_request`). Only a
person answers it, and the answer closes the escalation in the same
transaction (migration 0097); a person moving the task into a state that
ends the work answers every open one, the move being the decision.

A round only a person may close (``authorship.round_needs_person``) is not
an escalation: it is read from the moves every time it is asked
(:func:`waiting_for_a_person`), so there is no row to keep in step with
moves, edits of the workflow, deletes and restores (eighth verification of
task f17b0650).
"""

from __future__ import annotations

import datetime as dt
import enum
import math
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, NoReturn

from sqlalchemy import (
    ColumnElement,
    and_,
    exists,
    func,
    literal,
    select,
    true,
    tuple_,
    union_all,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from mycelium_core.errors import ConflictError, DomainError, ForbiddenError, NotFoundError
from mycelium_core.i18n import MessageCode, render
from mycelium_core.models.decision_request import DecisionSubject
from mycelium_core.models.escalation import EscalationReason, TaskEscalation
from mycelium_core.models.membership import Role
from mycelium_core.models.task import Task
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.models.verification import FailureCause, Verification, VerificationOutcome
from mycelium_core.models.workflow import ESCALATE_AFTER_FAILURES_MAX, WorkflowDefinition
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import audit, authorship, economics, person_notify
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import decision_requests as requests_svc
from mycelium_core.services import workflow as wf
from mycelium_core.services.decision_requests import OptionIn, RequestIn
from mycelium_core.services.economics import EconomicGrant
from mycelium_core.services.rbac import require_role
from mycelium_core.services.shown_text import IN_TITLE, quoted

_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


#: The kind of the notification that tells a task's owner it waits for them.
NOTIFICATION_KIND_ESCALATION = "escalation"


def _invalid(reason: str) -> DomainError:
    return DomainError(MessageCode.TASK_ESCALATION_INVALID, reason=reason)


def waiting() -> ColumnElement[bool]:
    """Whether the task has an open escalation, as a clause correlated on
    ``Task``: what the queue skips, and what the triggers of migration 0062
    read."""
    return exists().where(
        TaskEscalation.task_id == Task.id,
        TaskEscalation.resolved_at.is_(None),
    )


async def open_all(session: AsyncSession, *, task_id: uuid.UUID) -> list[TaskEscalation]:
    """The task's open escalations, one per reason, newest first."""
    return (await open_of(session, task_ids=[task_id])).get(task_id, [])


async def open_of(
    session: AsyncSession, *, task_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, list[TaskEscalation]]:
    """The open escalations of each task that has any, newest first."""
    found: dict[uuid.UUID, list[TaskEscalation]] = {}
    for e in (
        await session.execute(
            select(TaskEscalation)
            .where(TaskEscalation.task_id.in_(task_ids), TaskEscalation.resolved_at.is_(None))
            .order_by(TaskEscalation.raised_at.desc(), TaskEscalation.id.desc())
        )
    ).scalars():
        found.setdefault(e.task_id, []).append(e)
    return found


async def open_for(session: AsyncSession, *, task_id: uuid.UUID) -> TaskEscalation | None:
    """The newest open escalation of the task, or None."""
    found = await open_all(session, task_id=task_id)
    return found[0] if found else None


async def _open_of(
    session: AsyncSession, *, task_id: uuid.UUID, reason: EscalationReason
) -> TaskEscalation | None:
    return (
        await session.execute(
            select(TaskEscalation).where(
                TaskEscalation.task_id == task_id,
                TaskEscalation.reason == reason.value,
                TaskEscalation.resolved_at.is_(None),
            )
        )
    ).scalar_one_or_none()


async def assert_not_waiting(session: AsyncSession, *, task_id: uuid.UUID) -> None:
    """Refuse a model anything that would take a waiting task out of the
    person's hands, before it reaches the database: moving it, taking it or
    extending a possession of it (``tasks.set_state``,
    ``task_leases._admit``; ``task_leases.pull`` skips it), deleting,
    archiving or restoring it (``tasks._set``), or moving it to another
    project (``tag_assignment.set_structural``).

    The rule itself is not here. It is the triggers of migration 0062 on
    ``tasks``, ``task_tags`` and ``task_leases``, which refuse every such write whatever door
    reached them, cascades included (a purge of the task's project went
    through no door that asked: third verification of task f17b0650), and
    whose refusal is mapped to this same one (``db._refusal_from_trigger``).
    This is the readable early answer, and the one a take needs before it
    writes its lease. A person and the system are not stopped: the person is
    who it waits for (theory/Escalate.sym, MHIDE, MHOME and MPURGE).

    The task's content while it waits (its columns, checklist, tags,
    collaborators and dependencies) is held by the triggers of migration
    0093 alone, and nothing here asks first: their refusal is this same one,
    so a second check would be a second copy of the rule."""
    if not (await caller_svc.current(session)).is_model:
        return
    esc = await open_for(session, task_id=task_id)
    if esc is not None:
        raise ConflictError(MessageCode.TASK_ESCALATED, reason=esc.reason)


async def _raise(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    task_id: uuid.UUID,
    reason: EscalationReason,
    request: RequestIn | None,
    detail: dict[str, Any],
    on_behalf_of: uuid.UUID | None = None,
    realigned: bool = False,
) -> TaskEscalation:
    """Open an escalation of this reason, or return the one of this reason
    already open. Another reason open meanwhile is left as it is: each
    reason is its own question, answered on its own (``resolve``).

    The escalation names the worker of the call (``app.current_worker``),
    the same setting revisions, activity and moves are stamped from: a
    worker a caller wrote by hand was a second source, and a send-back by a
    change of project recorded none while the move beside it named the
    call's (third verification of task 06283377). ``on_behalf_of`` names
    another worker only where the caller is not the one the escalation is
    about: the sweep ending a possession nobody renewed, and a renewal
    refused for a spent budget, which name the holder.

    Written as one ``INSERT ... ON CONFLICT DO NOTHING`` on the index that
    holds one open escalation per task and reason: two writers that both
    find the reason due (the sweep and a release, both reading the budget
    spent) do not both insert, and the second waits for the first and then
    reads its row, rather than failing on the index (eighth verification of
    task f17b0650)."""
    existing = await _open_of(session, task_id=task_id, reason=reason)
    if existing is not None:
        return existing
    caller = await caller_svc.current(session)
    worker_id = (
        on_behalf_of if on_behalf_of is not None else await workers_svc.session_worker(session)
    )
    work_round = (
        await session.execute(select(Task.work_round).where(Task.id == task_id))
    ).scalar_one()
    raised_by = (
        await workers_svc.caller_identity(
            session, org_id=org_id, actor_id=actor_id, token_id=caller.token_id
        )
        # No actor: the sweep ending a possession nobody renewed.
        if actor_id is not None
        else None
    )
    inserted = (
        await session.execute(
            pg_insert(TaskEscalation)
            .values(
                id=uuid.uuid4(),
                org_id=org_id,
                task_id=task_id,
                reason=reason.value,
                detail=detail,
                work_round=work_round,
                raised_by_identity_id=raised_by,
                worker_id=worker_id,
            )
            .on_conflict_do_nothing(
                index_elements=[TaskEscalation.task_id, TaskEscalation.reason],
                index_where=TaskEscalation.resolved_at.is_(None),
            )
            .returning(TaskEscalation.id)
        )
    ).scalar_one_or_none()
    esc = await _open_of(session, task_id=task_id, reason=reason)
    if esc is None:  # pragma: no cover - the conflict is an open row of this reason
        raise ConflictError(MessageCode.TASK_ESCALATED, reason=reason.value)
    if inserted is not None:
        owner = await _owner(session, task_id)
        # The question the person answers: the agent's, or the server's own
        # where no agent wrote one (a spent budget, a send-back by a person
        # or by a change of workflow).
        if request is not None:
            await requests_svc.create(
                session,
                org_id=org_id,
                actor_id=actor_id,
                person_id=owner,
                subject=DecisionSubject.escalation,
                request=request,
                escalation_id=esc.id,
            )
        else:
            await requests_svc.create(
                session,
                org_id=org_id,
                actor_id=actor_id,
                person_id=owner,
                subject=DecisionSubject.escalation,
                request=await _servers_request(
                    session,
                    task_id=task_id,
                    owner=owner,
                    reason=reason,
                    detail=detail,
                    realigned=realigned,
                ),
                escalation_id=esc.id,
                check_state=False,
            )
        await audit.log(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="task",
            entity_id=task_id,
            action="escalate",
            diff={"escalation_id": str(esc.id), "reason": reason.value, **detail},
        )
        # The owner is told, unless the owner opened it by their own act.
        by_the_owner = caller.is_person and actor_id == owner
        if not by_the_owner:
            await tell_opened(session, esc)
    return esc


_QUESTION_TEXT: dict[EscalationReason, MessageCode] = {
    EscalationReason.rounds: MessageCode.DECISION_Q_ROUNDS,
    EscalationReason.budget: MessageCode.DECISION_Q_BUDGET,
    EscalationReason.spec: MessageCode.DECISION_Q_SPEC,
    EscalationReason.scope: MessageCode.DECISION_Q_SCOPE,
}


async def _servers_request(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    owner: uuid.UUID,
    reason: EscalationReason,
    detail: dict[str, Any],
    realigned: bool,
) -> RequestIn:
    """The question the server asks when no agent wrote one, in the owner's
    language. Its options are what the person can decide from there: a
    budget spent asks for a new one (going on without it brings the task
    straight back, since the next take finds it spent), any other reason for
    another round; both offer to record that the task will not be done, and
    admit the person's own words. The context says what the server
    measured, except the tokens and credits of a budget, which are the
    owner's to read on the task (docs/adr/0109) while the request is read by
    whoever reads the escalation."""
    lang = await person_notify.language_of(session, owner)
    question = render(_QUESTION_TEXT[reason], lang)
    if realigned:
        context = render(MessageCode.DECISION_CTX_REALIGNED, lang)
    elif reason is EscalationReason.rounds:
        context = render(
            MessageCode.DECISION_CTX_ROUNDS,
            lang,
            failures=detail.get("failures"),
            threshold=detail.get("threshold"),
        )
    else:
        context = render(_REASON_TEXT[reason.value], lang)
    wontfix = OptionIn(
        label=render(MessageCode.DECISION_OPT_WONTFIX, lang),
        consequence=render(MessageCode.DECISION_OPT_WONTFIX_THEN, lang),
        act=requests_svc.ActIn(
            operation="tasks.decide",
            params={
                "kind": "wontfix",
                "task_ids": [str(task_id)],
                "reason": render(MessageCode.DECISION_WONTFIX_REASON, lang, question=question),
            },
            editable=["reason"],
        ),
    )
    if reason is EscalationReason.budget:
        task = (
            await session.execute(
                select(Task.budget_tokens, Task.budget_credits, Task.budget_seconds).where(
                    Task.id == task_id
                )
            )
        ).one()
        first = OptionIn(
            label=render(MessageCode.DECISION_OPT_SET_BUDGET, lang),
            consequence=render(MessageCode.DECISION_OPT_SET_BUDGET_THEN, lang),
            act=requests_svc.ActIn(
                operation="tasks.set_budget",
                params={
                    "task_id": str(task_id),
                    "tokens": task.budget_tokens,
                    "credits": (
                        str(task.budget_credits) if task.budget_credits is not None else None
                    ),
                    "seconds": task.budget_seconds,
                },
                editable=["tokens", "credits", "seconds"],
            ),
        )
        why = render(MessageCode.DECISION_REC_BUDGET, lang)
    else:
        first = OptionIn(
            label=render(MessageCode.DECISION_OPT_ANOTHER_ROUND, lang),
            consequence=render(MessageCode.DECISION_OPT_ANOTHER_ROUND_THEN, lang),
        )
        why = render(MessageCode.DECISION_REC_ROUNDS, lang)
    return RequestIn(
        context=context,
        question=question,
        options=[first, wontfix],
        recommended=first.label,
        recommendation=why,
        admits_other=True,
    )


_REASON_TEXT: dict[str, MessageCode] = {
    EscalationReason.rounds.value: MessageCode.ESCALATION_REASON_ROUNDS,
    EscalationReason.budget.value: MessageCode.ESCALATION_REASON_BUDGET,
    EscalationReason.spec.value: MessageCode.ESCALATION_REASON_SPEC,
    EscalationReason.scope.value: MessageCode.ESCALATION_REASON_SCOPE,
}


async def _owner(session: AsyncSession, task_id: uuid.UUID) -> uuid.UUID:
    return (await session.execute(select(Task.owner_id).where(Task.id == task_id))).scalar_one()


async def tell_opened(session: AsyncSession, esc: TaskEscalation) -> int:
    """Tell the task's owner that the task waits for their decision: the
    reason and the whole of its request, with the link to answer it (task
    1aa26d26; docs/adr/0122, decision 3).

    Sent when the escalation opens, except to a person who opened it by
    their own act: they know. Once per escalation and channel."""
    task = (
        await session.execute(select(Task.title, Task.owner_id).where(Task.id == esc.task_id))
    ).one()
    lang = await person_notify.language_of(session, task.owner_id)
    request = await requests_svc.of_escalation(session, esc.id)
    lines = [render(_REASON_TEXT[esc.reason], lang), *requests_svc.as_message(request, lang)]
    return await person_notify.tell(
        session,
        org_id=esc.org_id,
        person_id=task.owner_id,
        kind=NOTIFICATION_KIND_ESCALATION,
        title=render(MessageCode.ESCALATION_TITLE, lang, title=quoted(task.title, IN_TITLE)),
        body="\n".join(lines),
        dedupe_key=f"escalation:{esc.id}",
        task_id=esc.task_id,
    )


async def failures_since_last(session: AsyncSession, *, task_id: uuid.UUID) -> int:
    """Send-backs from a checking station since the task last came back to
    a person (any reason) or, once that was resolved, since the person
    decided; since it was created when it never came back. A send-back a
    person makes while the task waits is counted until they decide, and not
    after: the decision is what the agents carry on from
    (theory/Escalate.sym, PRES). A task taken out of a station by a change
    of its workflow is a send-back too (cause ``realigned``,
    ``tasks.realign_state``)."""
    last = (
        select(func.max(func.coalesce(TaskEscalation.resolved_at, TaskEscalation.raised_at)))
        .where(TaskEscalation.task_id == task_id)
        .scalar_subquery()
    )
    return int(
        (
            await session.execute(
                select(func.count())
                .select_from(Verification)
                .where(
                    Verification.task_id == task_id,
                    Verification.outcome == VerificationOutcome.todo.value,
                    Verification.recorded_at > func.coalesce(last, _EPOCH),
                )
            )
        ).scalar_one()
    )


async def after_check(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    verification: Verification,
    request: RequestIn | None,
    workflow_id: uuid.UUID | None = None,
) -> TaskEscalation | None:
    """Escalate on the check just recorded, when it is the send-back that
    reaches the workflow's threshold or one that blames the specification.
    An agent sending the work back that far writes the request the person
    decides on; without one the move is refused (``request_missing``). A
    person or the server sending it back leaves the question to the server.

    The threshold is the task's workflow's, or ``workflow_id``'s: the one
    whose station the work left, when a change of workflow took it out
    (``tasks.realign_state``), so moving the task to a workflow that allows
    more send-backs does not raise the bar it is measured against."""
    if verification.outcome != VerificationOutcome.todo.value:
        if request is not None:
            raise _invalid("request_not_asked")
        return None
    threshold = (
        await wf.get_workflow(session, workflow_id)
        if workflow_id is not None
        else await wf.effective_workflow_for_task(session, org_id, task_id)
    ).escalate_after_failures
    failures = await failures_since_last(session, task_id=task_id)
    reason: EscalationReason | None = None
    if verification.cause == FailureCause.spec.value:
        reason = EscalationReason.spec
    elif failures >= threshold:
        reason = EscalationReason.rounds
    if reason is None:
        if request is not None:
            raise _invalid("request_not_asked")
        return None
    # A send-back the server records for a change of workflow has no
    # checker to write a request (``FailureCause.realigned``).
    realigned = verification.cause == FailureCause.realigned.value
    if request is None and not realigned and (await caller_svc.current(session)).is_model:
        raise _invalid("request_missing")
    return await _raise(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        reason=reason,
        request=request,
        detail={
            "failures": failures,
            "threshold": threshold,
            "verification_id": str(verification.id),
        },
        realigned=realigned,
    )


@dataclass(frozen=True, slots=True)
class Spend:
    """What the task's possessions cost. Seconds are measured by the server.
    Tokens and credits are what the models declared as their possessions
    ended: the sum, None when none declared any. It is the whole spend only
    when nobody left it out (``*_undeclared``) and no model holds the task
    now (``held``). Zero is a cost: a model declared it, or only people held
    the task."""

    tokens: int | None
    credits: Decimal | None
    seconds: int
    #: The models' possessions that ended, which ``*_undeclared`` counts among.
    possessions: int
    #: Whether a model holds the task now: it declares its cost as it ends.
    held: bool
    tokens_undeclared: int
    credits_undeclared: int


class BudgetCheck(enum.StrEnum):
    """Whether a spend is within a limit. ``unknown`` is neither: what was
    declared is below it and something was not declared."""

    within = "within"
    exceeded = "exceeded"
    unknown = "unknown"


def check_limit[N: (int, Decimal)](
    limit: N | None, spent: N | None, *, partial: bool = False
) -> BudgetCheck | None:
    """None where there is no limit. What is known is the least that was
    spent, so once it reaches the limit the rest does not matter; a limit of
    zero is reached by anything."""
    if limit is None:
        return None
    if (spent or 0) >= limit:
        return BudgetCheck.exceeded
    return BudgetCheck.unknown if partial else BudgetCheck.within


@dataclass(frozen=True, slots=True)
class BudgetChecks:
    tokens: BudgetCheck | None
    credits: BudgetCheck | None
    seconds: BudgetCheck | None


def check_budget(task: Task, spend: Spend) -> BudgetChecks:
    """Each limit of the task against what it spent: the one place the two
    are compared, for the escalation and for every surface."""
    return BudgetChecks(
        tokens=check_limit(
            task.budget_tokens, spend.tokens, partial=spend.held or spend.tokens_undeclared > 0
        ),
        credits=check_limit(
            task.budget_credits, spend.credits, partial=spend.held or spend.credits_undeclared > 0
        ),
        seconds=check_limit(task.budget_seconds, spend.seconds),
    )


#: What a budget escalation's ``detail`` says that is the owner's
#: (docs/adr/0109): the tokens and credits spent against their limits.
#: Seconds are time, which every member reads.
_ECONOMIC_OVER_KEYS = frozenset({"tokens", "credits"})


def visible_detail(detail: dict[str, Any], grant: EconomicGrant | None) -> dict[str, Any]:
    """An escalation's measured detail as the caller may read it: whole with
    the economic grant; without it the tokens and credits of a budget
    escalation are withheld (``None``), and that they were over is kept,
    which is the reason the person is asked."""
    if grant is not None or not isinstance(detail.get("over"), dict):
        return detail
    over = {k: (None if k in _ECONOMIC_OVER_KEYS else v) for k, v in detail["over"].items()}
    return {**detail, "over": over}


def _held_seconds() -> Any:
    """The seconds the selected possessions held, to the microsecond: each
    from its take to its end, one still held up to now."""
    return func.coalesce(
        func.sum(
            func.extract(
                "epoch",
                func.coalesce(TaskLease.released_at, func.now()) - TaskLease.acquired_at,
            )
        ),
        0,
    )


def _whole_seconds_up(seconds: Decimal | float | int) -> int:
    """A spend in seconds as the whole seconds the budget is counted in,
    rounded up. Rounding down, which ``int()`` did, let a model hold the
    task past its budget: 50.5 s spent of 120 was counted 50 and the take
    granted 70, and the rows held 120.5 (second verification of task
    df71c84f, which theory/Lease.sym's exact bound made visible). Up, the
    count is never below what was held, so a grant from it never passes
    the budget, and a refusal comes at most a second early."""
    return math.ceil(Decimal(seconds))


async def spent(session: AsyncSession, *, task_id: uuid.UUID) -> Spend:
    """What the task's possessions cost: the tokens and credits their
    holders reported, and the seconds the server measured, a possession
    still held counted up to now (second verification of task f17b0650: a
    holder that renewed forever never ended one, and was never counted),
    the sum rounded up to the whole second (:func:`_whole_seconds_up`).

    A person's possession spends no tokens: it declares nothing because there
    is nothing to declare."""
    ended = and_(TaskLease.by_model, TaskLease.released_at.is_not(None))
    tokens, credits, seconds, possessions, held, no_tokens, no_credits = (
        await session.execute(
            select(
                func.sum(TaskLease.cost_tokens),
                func.sum(TaskLease.cost_credits),
                _held_seconds(),
                func.count().filter(ended),
                func.count().filter(TaskLease.by_model, TaskLease.released_at.is_(None)),
                func.count().filter(ended, TaskLease.cost_tokens.is_(None)),
                func.count().filter(ended, TaskLease.cost_credits.is_(None)),
            ).where(TaskLease.task_id == task_id)
        )
    ).one()
    if not possessions and not held:
        tokens, credits = tokens or 0, credits or Decimal(0)
    return Spend(
        tokens=None if tokens is None else int(tokens),
        credits=credits,
        seconds=_whole_seconds_up(seconds),
        possessions=possessions,
        held=held > 0,
        tokens_undeclared=no_tokens,
        credits_undeclared=no_credits,
    )


async def renewal_over_budget(
    session: AsyncSession, *, lease: TaskLease, until: dt.datetime
) -> dict[str, Any] | None:
    """Whether holding ``lease`` until ``until`` would take the task past its
    budget in seconds: the seconds of its other possessions and this one's
    from its take to the new deadline. What a renewal, or a holder taking
    again what it holds, is refused on (``task_leases.renew``,
    ``task_leases.acquire``). The detail of the escalation, or None.

    The two terms are added to the microsecond and the sum rounded up once:
    rounding each down let 300.5 + 160.5 pass as 460 against a budget of
    460 (second verification of task df71c84f). The budget is whole
    seconds, so the rounded sum is within it exactly when the held time
    is."""
    budget = (
        await session.execute(select(Task.budget_seconds).where(Task.id == lease.task_id))
    ).scalar_one()
    if budget is None:
        return None
    others = (
        await session.execute(
            select(_held_seconds()).where(
                TaskLease.task_id == lease.task_id, TaskLease.id != lease.id
            )
        )
    ).scalar_one()
    this = until - lease.acquired_at
    would = _whole_seconds_up(
        Decimal(others)
        + Decimal(this.days * 86400 + this.seconds)
        + Decimal(this.microseconds) / 1_000_000
    )
    if would <= budget:
        return None
    return {"over": {"seconds": {"would_hold": would, "budget": budget}}}


async def seconds_left(session: AsyncSession, *, task_id: uuid.UUID) -> int | None:
    """What the task's budget in seconds leaves, its possessions counted to
    now; None when it has none. What a take is granted at most
    (``task_leases._take``): a possession granted past it would be spent
    before anything could refuse it (third verification of task f17b0650
    measured 86400 seconds over a budget through a pull)."""
    budget = (
        await session.execute(select(Task.budget_seconds).where(Task.id == task_id))
    ).scalar_one()
    if budget is None:
        return None
    return max(0, int(budget) - (await spent(session, task_id=task_id)).seconds)


async def spent_by_others(
    session: AsyncSession, *, task_id: uuid.UUID, lease_id: uuid.UUID | None
) -> int | None:
    """The whole seconds the task's possessions other than ``lease_id`` have
    held, rounded up as :func:`spent` rounds; None when the task has no
    budget in seconds. Recorded on the lease a model is granted
    (``task_leases._admit``), from which the database caps the push of its
    deadline by the worker's activity at what the budget leaves (migration
    0098, ``task_leases_keep_alive``): the other possessions are released
    while this one is live, so the number does not move under it."""
    budget = (
        await session.execute(select(Task.budget_seconds).where(Task.id == task_id))
    ).scalar_one()
    if budget is None:
        return None
    others = TaskLease.task_id == task_id
    if lease_id is not None:
        others = and_(others, TaskLease.id != lease_id)
    held = (await session.execute(select(_held_seconds()).where(others))).scalar_one()
    return _whole_seconds_up(held)


async def refuse_renewal(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    lease: TaskLease,
    detail: dict[str, Any],
) -> NoReturn:
    """Refuse a renewal that would take the task past its budget: the
    possession ends now, its seconds counted to now, the task returns to a
    person, and the holder is told so with ``task.lease.budget_spent`` and
    the escalation's id.

    The end and the escalation are committed before the refusal is raised
    (``tenant_checkpoint``), because a refusal rolls back the transaction
    it is raised in, and these two must outlive it: the possession did end,
    and the person must see why. A savepoint would not do it: it nests in
    the transaction the refusal rolls back. Answering with the lease
    instead, released, was the previous form, and a client reading its
    ``expires_at`` was told it held what it did not (third verification of
    task f17b0650). The checkpoint commits whatever the transaction holds,
    which on every door that renews (REST, MCP, a holder taking again what
    it holds) is this call alone."""
    from mycelium_core.db import tenant_checkpoint
    from mycelium_core.models.task_lease import LeaseRelease
    from mycelium_core.services import task_leases as leases_svc

    holder_worker_id = lease.holder_worker_id
    await leases_svc.release(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=lease.task_id,
        reason=LeaseRelease.expired,
        require_holder=False,
    )
    esc = await _raise(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=lease.task_id,
        reason=EscalationReason.budget,
        request=None,
        detail=detail,
        on_behalf_of=holder_worker_id,
    )
    escalation_id = str(esc.id)
    await tenant_checkpoint(session)
    raise ConflictError(MessageCode.LEASE_BUDGET_SPENT, escalation_id=escalation_id)


def _exhausted(task: Task, spend: Spend, checks: BudgetChecks) -> dict[str, Any] | None:
    """The limits the spend reached, or None. ``spent`` is None where nobody
    declared any and the limit is zero, which anything reaches."""
    over: dict[str, Any] = {}
    if checks.tokens is BudgetCheck.exceeded:
        over["tokens"] = {"spent": spend.tokens, "budget": task.budget_tokens}
    if checks.credits is BudgetCheck.exceeded:
        over["credits"] = {
            "spent": None if spend.credits is None else str(spend.credits),
            "budget": str(task.budget_credits),
        }
    if checks.seconds is BudgetCheck.exceeded:
        over["seconds"] = {"spent": spend.seconds, "budget": task.budget_seconds}
    return over or None


async def record_unknown_budget(
    session: AsyncSession, *, org_id: uuid.UUID, task_id: uuid.UUID
) -> None:
    """Record on the task that a model's possession ended and left a limit
    that cannot be checked. Called where one ends and nowhere else
    (``task_leases._end_leases``), so there is at most one for each, however
    it ended. No actor: the server observed it. No amount goes in it: the log
    is not behind the grant that shows amounts (docs/adr/0109).
    ``scripts/perf/unknown_budgets.sql`` counts these by week."""
    task = (await session.execute(select(Task).where(Task.id == task_id))).scalar_one()
    if task.budget_tokens is None and task.budget_credits is None:
        return
    spend = await spent(session, task_id=task_id)
    checks = check_budget(task, spend)
    undeclared = {
        name: count
        for name, check, count in (
            ("tokens", checks.tokens, spend.tokens_undeclared),
            ("credits", checks.credits, spend.credits_undeclared),
        )
        if check is BudgetCheck.unknown
    }
    if undeclared:
        await audit.log(
            session,
            org_id=org_id,
            actor_id=None,
            entity="task",
            entity_id=task_id,
            action="budget_unknown",
            diff={"undeclared": undeclared, "possessions": spend.possessions},
        )


async def after_spend(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    task_id: uuid.UUID,
    on_behalf_of: uuid.UUID | None = None,
    ends_work: bool = False,
) -> TaskEscalation | None:
    """Escalate when the task's spend has reached its budget, after a move
    or a release ended a possession. An unknown spend escalates nothing:
    nothing says the limit was reached. A move that ends the work escalates
    nothing: there is nothing left to spend on. The escalation names the
    worker of the call; ``on_behalf_of`` only for the sweep (``_raise``)."""
    if ends_work:
        return None
    task = (await session.execute(select(Task).where(Task.id == task_id))).scalar_one()
    if task.budget_tokens is None and task.budget_credits is None and task.budget_seconds is None:
        return None
    spend = await spent(session, task_id=task_id)
    over = _exhausted(task, spend, check_budget(task, spend))
    if over is None:
        return None
    return await _raise(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        reason=EscalationReason.budget,
        request=None,
        detail={"over": over},
        on_behalf_of=on_behalf_of,
    )


def _persons_round() -> Any:
    """A round only a person may close, on a task in a state that does not
    close the work: in such a round only a person reaches one (no model
    closes it), so a task a person closed waits for nobody. Any other state
    counts, a checking station or not: a checker that sends the work back
    leaves the round as it was (ninth verification of task f17b0650).

    The state's flag is read as a scalar subquery of the task, so a
    statement that reads this clause needs no join of its own and the
    planner reaches the task from the rounds, asking its state afterwards.
    Joined, or as an IN the planner pulls up into a join, the states were
    joined to the rounds first and each task fetched once per state
    (task c3e6584f: 1,200 lookups for 400 rounds, 3,600 buffers)."""
    from mycelium_core.models.workflow import WorkflowState

    closes_work = (
        select(WorkflowState.closes_work).where(WorkflowState.id == Task.state_id).scalar_subquery()
    )
    return and_(closes_work.is_(False), authorship.round_needs_person())


def _waiting_branches(
    org_id: uuid.UUID,
    *columns: Any,
    owner_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
) -> Any:
    """The tasks that wait for a person, ``columns`` of each and whether its
    round is a person's (``person``): the live tasks of the workspace with
    an open escalation (:func:`waiting`), and the others in a round only a
    person may close (:func:`_persons_round`), as one UNION ALL.

    The two are read apart, each driven from its own side: the open
    escalations, and the rounds of ``task_rounds_needing_person`` through
    its partial index (migration 0075). Asked as one OR over every task, the
    planner can make neither a join, and scanned the whole workspace: about
    490 ms a page at 20,000 tasks, 50 ms at 2,000, for the same 120 tasks
    waiting (task c3e6584f). Read apart, the cost follows the tasks that
    wait and the moves of unattributed models, not the size of the
    workspace. The second branch leaves out what the first lists, so no
    task appears twice, and both reuse the two clauses as they are. The
    columns travel in the branches rather than being joined back to
    ``tasks`` afterwards, which the planner did by scanning the workspace
    again.

    ``owner_id`` narrows both branches to the tasks that person owns: the
    person who answers for a task is the one it waits for (Oggi,
    ``attention.today``). ``project_id`` narrows them to a project's tasks
    (``startup_context``)."""
    live: tuple[Any, ...] = (Task.org_id == org_id, Task.deleted_at.is_(None))
    if owner_id is not None:
        live = (*live, Task.owner_id == owner_id)
    if project_id is not None:
        tagged = select(TaskTag.task_id).where(TaskTag.tag_id == project_id)
        live = (*live, Task.id.in_(tagged))
    escalated = select(*columns, _persons_round().label("person")).where(*live, waiting())
    persons = select(*columns, true().label("person")).where(*live, _persons_round(), ~waiting())
    return union_all(escalated, persons).subquery("waiting_for_a_person")


def waiting_page_query(
    org_id: uuid.UUID,
    *,
    limit: int,
    after: tuple[dt.datetime, uuid.UUID] | None,
    owner_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
) -> Any:
    """The statement of a page of :func:`waiting_for_a_person`: each task
    and whether its round is a person's, oldest first."""
    branches = _waiting_branches(
        org_id, *Task.__table__.columns, owner_id=owner_id, project_id=project_id
    )
    task = aliased(Task, branches)
    q = select(task, branches.c.person)
    if after is not None:
        q = q.where(tuple_(task.created_at, task.id) > tuple_(literal(after[0]), literal(after[1])))
    return q.order_by(task.created_at, task.id).limit(limit)


def waiting_count_query(org_id: uuid.UUID, *, project_id: uuid.UUID | None = None) -> Any:
    """The statement of :func:`count_waiting_for_a_person`."""
    return select(func.count()).select_from(
        _waiting_branches(org_id, Task.id, project_id=project_id)
    )


async def waiting_for_a_person(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    limit: int = 100,
    after: tuple[dt.datetime, uuid.UUID] | None = None,
    owner_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
) -> list[tuple[Task, list[str], bool]]:
    """Every task of the workspace that waits for a person: one with an open
    escalation, and one in a round only a person may close
    (``authorship.round_needs_person``: a model whose principal nobody
    named worked in it, so no model closes it), in any state but one that
    closes the work. The second is read from the moves at every call, never
    stored, so no move, edit of the workflow, delete or restore can leave it
    out of step (eighth verification of task f17b0650). Archived tasks are
    listed: an archived task still waits. Deleted ones are not, and a model
    cannot delete or archive a task in such a round (the trigger of
    migration 0062).

    Oldest task first, ``limit`` of them after the task ``after`` names
    (its ``created_at`` and id, the keyset of the page before): a task that
    waits is never pushed off the first page by tasks that came to wait
    after it (ninth verification). Returns each task with the reasons
    open, newest first, and whether its round is a person's to close."""
    await require_role(session, org_id, actor_id, Role.member)
    rows = (
        await session.execute(
            waiting_page_query(
                org_id, limit=limit, after=after, owner_id=owner_id, project_id=project_id
            )
        )
    ).all()
    found = await open_of(session, task_ids=[task.id for task, _ in rows])
    return [
        (task, [e.reason for e in found.get(task.id, ())], bool(person)) for task, person in rows
    ]


async def count_waiting_for_a_person(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_id: uuid.UUID | None = None,
) -> int:
    """How many tasks :func:`waiting_for_a_person` lists over all its pages."""
    await require_role(session, org_id, actor_id, Role.member)
    return int(
        (await session.execute(waiting_count_query(org_id, project_id=project_id))).scalar_one()
    )


async def round_is_a_persons(session: AsyncSession, *, task_id: uuid.UUID) -> bool:
    """Whether the task is in a round only a person may close, in a state
    that does not close the work: what :func:`waiting_for_a_person` lists it
    for."""
    return bool(
        (
            await session.execute(select(_persons_round()).where(Task.id == task_id))
        ).scalar_one_or_none()
    )


async def escalate(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    reason: EscalationReason,
    request: RequestIn,
    worker_id: uuid.UUID | None = None,
) -> TaskEscalation:
    """Send the task back to a person, with the question it decides: the
    agent would cut, split or drop it (``scope``), or finds its acceptance ambiguous or
    contradictory (``spec``). Ends the caller's own possession of it, since
    nothing more is to be done until the person decides. The thresholds
    (``rounds``, ``budget``) are the server's to raise, not a caller's."""
    from mycelium_core.models.task_lease import LeaseRelease
    from mycelium_core.services import task_leases as leases_svc

    await require_role(session, org_id, actor_id, Role.member)
    # Declared before anything else, so the escalation names it whether or
    # not a possession is released below.
    worker_id = await workers_svc.call_worker(
        session, org_id=org_id, actor_id=actor_id, worker_id=worker_id
    )
    if reason not in (EscalationReason.scope, EscalationReason.spec):
        raise _invalid("reason_is_the_servers")
    task = await leases_svc._lock_task(session, task_id)
    if task is None or task.org_id != org_id or task.deleted_at is not None:
        raise NotFoundError(MessageCode.TASK_NOT_FOUND)
    open_now = await open_for(session, task_id=task_id)
    if open_now is not None:
        raise ConflictError(MessageCode.TASK_ESCALATED, reason="already_waiting")
    lease = await leases_svc.live_lease(session, task_id=task_id)
    if lease is not None:
        holder = await leases_svc.resolve_holder(
            session, org_id=org_id, actor_id=actor_id, worker_id=worker_id
        )
        if holder.holds(lease):
            await leases_svc.release(
                session,
                org_id=org_id,
                actor_id=actor_id,
                task_id=task_id,
                reason=LeaseRelease.explicit,
                worker_id=worker_id,
                handoff_owed=False,
            )
    return await _raise(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        reason=reason,
        request=request,
        detail={},
    )


async def _require_person(session: AsyncSession) -> caller_svc.Caller:
    caller = await caller_svc.current(session)
    if not caller.is_person:
        raise ForbiddenError(MessageCode.TASK_ESCALATION_PERSON_ONLY)
    return caller


async def resolve_by_move(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    into_state: str,
) -> TaskEscalation | None:
    """A person moving a waiting task into a state that ends the work has
    decided every question open on it: the move is the answer to each
    request, and the database closes each escalation with its answer
    (migration 0097). Any other move by a person leaves the task waiting,
    and a model's is refused before it gets here. Returns the last one
    closed."""
    caller = await caller_svc.current(session)
    if not caller.is_person:
        return None
    closed = None
    for esc in await open_all(session, task_id=task_id):
        answered = await requests_svc.answer_by_move(
            session,
            org_id=org_id,
            actor_id=actor_id,
            row=await requests_svc.of_escalation(session, esc.id),
            state_name=into_state,
        )
        if answered:
            await session.refresh(esc)
            closed = esc
    return closed


async def admit_set_budget(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID
) -> None:
    """What refuses a budget before anything is read: setting it writes the
    tokens and credits, which are the owner's (docs/adr/0109). Asked by
    :func:`set_budget` and, for the same caller, before a model's proposal
    of it is written, so a proposal nobody could confirm is not made."""
    await economics.grant_to_write(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task_budget",
        written=economics.ECONOMIC_INPUTS["task_budget"],
    )


async def set_budget(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    tokens: int | None,
    credits: Decimal | None,
    seconds: int | None,
) -> Task:
    """Set what the task may cost; None clears a limit. A person's act: a
    budget an agent could raise would bound nothing. A budget set at or
    below what was already spent sends the task back at once.

    Every limit is replaced, the tokens and credits included, so any call
    writes them: it is the owner's (docs/adr/0109), asked first."""
    await admit_set_budget(session, org_id=org_id, actor_id=actor_id)
    await _require_person(session)
    task = (
        await session.execute(
            select(Task).where(Task.id == task_id, Task.org_id == org_id, Task.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    if task is None:
        raise NotFoundError(MessageCode.TASK_NOT_FOUND)
    if any(v is not None and v < 0 for v in (tokens, credits, seconds)):
        raise _invalid("budget_negative")
    task.budget_tokens, task.budget_credits, task.budget_seconds = tokens, credits, seconds
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task_id,
        action="set_budget",
        diff={
            "tokens": tokens,
            "credits": str(credits) if credits is not None else None,
            "seconds": seconds,
        },
    )
    await after_spend(session, org_id=org_id, actor_id=actor_id, task_id=task_id)
    return task


@dataclass(frozen=True, slots=True)
class State:
    escalations: list[TaskEscalation]
    threshold: int
    failures: int
    budget_tokens: int | None
    budget_credits: Decimal | None
    budget_seconds: int | None
    spend: Spend
    checks: BudgetChecks


async def get(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, escalation_id: uuid.UUID
) -> TaskEscalation:
    """One escalation, read as :func:`state_of` reads its task's: by a
    member, on a task of the workspace that is not in the bin."""
    await require_role(session, org_id, actor_id, Role.member)
    row = (
        await session.execute(
            select(TaskEscalation)
            .join(Task, Task.id == TaskEscalation.task_id)
            .where(
                TaskEscalation.id == escalation_id,
                Task.org_id == org_id,
                Task.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(MessageCode.TASK_NOT_FOUND)
    return row


async def state_of(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, task_id: uuid.UUID
) -> State:
    """Everything that decides whether the task comes back to a person:
    its escalations, newest first, the send-backs counted against the
    workflow's threshold, and its budget against what it spent."""
    await require_role(session, org_id, actor_id, Role.member)
    task = (
        await session.execute(
            select(Task).where(Task.id == task_id, Task.org_id == org_id, Task.deleted_at.is_(None))
        )
    ).scalar_one_or_none()
    if task is None:
        raise NotFoundError(MessageCode.TASK_NOT_FOUND)
    rows = (
        await session.execute(
            select(TaskEscalation)
            .where(TaskEscalation.task_id == task_id)
            .order_by(TaskEscalation.raised_at.desc(), TaskEscalation.id.desc())
        )
    ).scalars()
    workflow = await wf.effective_workflow_for_task(session, org_id, task_id)
    spend = await spent(session, task_id=task_id)
    return State(
        escalations=list(rows),
        threshold=workflow.escalate_after_failures,
        failures=await failures_since_last(session, task_id=task_id),
        budget_tokens=task.budget_tokens,
        budget_credits=task.budget_credits,
        budget_seconds=task.budget_seconds,
        spend=spend,
        checks=check_budget(task, spend),
    )


def check_threshold(failures: int) -> None:
    """Refuse a threshold the workflow's row would not hold, in words, before
    the database does (``ck_workflow_defs_escalate_after_failures_range``).
    Asked wherever one is given: set by a person, or imported with a
    workflow."""
    if not 1 <= failures <= ESCALATE_AFTER_FAILURES_MAX:
        raise _invalid("threshold_out_of_range")


async def set_threshold(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    workflow_id: uuid.UUID,
    failures: int,
) -> int:
    """Set how many send-backs bring a workflow's task back to a person. The
    workflow governs the agents, so editing it is an admin's and a person's
    act, as every other edit of it (``workflow._require_not_a_model``)."""
    await require_role(session, org_id, actor_id, Role.admin)
    await _require_person(session)
    check_threshold(failures)
    definition = (
        await session.execute(
            select(WorkflowDefinition).where(
                WorkflowDefinition.id == workflow_id, WorkflowDefinition.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if definition is None:
        raise NotFoundError(MessageCode.WORKFLOW_NOT_FOUND)
    before = definition.escalate_after_failures
    definition.escalate_after_failures = failures
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="workflow",
        entity_id=workflow_id,
        action="set_escalation_threshold",
        diff={"from": before, "to": failures},
    )
    return failures


#: The longest deadlines a workflow may set, in hours: a month before a
#: decision is at risk, three before it is late. Past them a deadline says
#: nothing a person would act on.
MAX_AT_RISK_HOURS = 720
MAX_OVERDUE_HOURS = 2160


def check_deadlines(at_risk_hours: int, overdue_hours: int) -> None:
    if not 1 <= at_risk_hours <= MAX_AT_RISK_HOURS:
        raise _invalid("at_risk_hours_out_of_range")
    if not at_risk_hours < overdue_hours <= MAX_OVERDUE_HOURS:
        raise _invalid("overdue_hours_out_of_range")


async def set_deadlines(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    workflow_id: uuid.UUID,
    at_risk_hours: int,
    overdue_hours: int,
) -> tuple[int, int]:
    """Set how long an escalation of a workflow's task stays open before its
    owner is told it is at risk, and then late (task 1aa26d26). Part of the
    workflow, so a person's act, by an admin, as ``set_threshold``."""
    await require_role(session, org_id, actor_id, Role.admin)
    await _require_person(session)
    check_deadlines(at_risk_hours, overdue_hours)
    definition = (
        await session.execute(
            select(WorkflowDefinition).where(
                WorkflowDefinition.id == workflow_id, WorkflowDefinition.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if definition is None:
        raise NotFoundError(MessageCode.WORKFLOW_NOT_FOUND)
    before = [definition.escalation_at_risk_hours, definition.escalation_overdue_hours]
    definition.escalation_at_risk_hours = at_risk_hours
    definition.escalation_overdue_hours = overdue_hours
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="workflow",
        entity_id=workflow_id,
        action="set_escalation_deadlines",
        diff={"from": before, "to": [at_risk_hours, overdue_hours]},
    )
    return at_risk_hours, overdue_hours
