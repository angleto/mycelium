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
  written decision, and says so (:func:`escalate`);
- ``unattributed``: the task reached a checking station in a round only a
  person may close (:func:`sync_unattributed`).

An escalation is one reason. Several may be open together, one per reason,
and resolving one leaves the others open: a person answering one question
does not answer another, nor hide a round that is theirs to close (seventh
verification of task f17b0650).

While an escalation that stops the models is open no model moves the task,
takes it, or is handed it by the queue (:func:`assert_not_waiting`,
:func:`waiting`), and only a person resolves it (:func:`resolve`), with what
they decided; a person moving the task into a state that ends the work
resolves every open one, the move being the decision. ``unattributed``
stops no model and nobody resolves it: it is open exactly while the task is
in a checking station in such a round, and ends with the round. An agent
that escalates writes a proposal: the decision comes back to the person with
the option already worked out.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, NoReturn

from sqlalchemy import ColumnElement, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import ConflictError, DomainError, ForbiddenError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.escalation import (
    STOPPING_REASONS,
    EscalationReason,
    TaskEscalation,
)
from mycelium_core.models.membership import Role
from mycelium_core.models.task import Task
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.verification import FailureCause, Verification, VerificationOutcome
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import audit
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import workflow as wf
from mycelium_core.services.rbac import require_role

PROPOSAL_MAX = 8000
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


def _invalid(reason: str) -> DomainError:
    return DomainError(MessageCode.TASK_ESCALATION_INVALID, reason=reason)


def _proposal(text: str | None) -> str | None:
    if text is None:
        return None
    text = text.strip()
    if len(text) > PROPOSAL_MAX:
        raise _invalid("proposal_too_long")
    return text or None


def waiting() -> ColumnElement[bool]:
    """Whether the task has an open escalation of a reason that stops the
    models, as a clause correlated on ``Task``: what the queue skips, and
    what the triggers of migration 0062 read."""
    return exists().where(
        TaskEscalation.task_id == Task.id,
        TaskEscalation.resolved_at.is_(None),
        TaskEscalation.reason.in_(STOPPING_REASONS),
    )


async def open_all(session: AsyncSession, *, task_id: uuid.UUID) -> list[TaskEscalation]:
    """The task's open escalations, one per reason: those that stop the
    models first, then newest first."""
    rows = (
        await session.execute(
            select(TaskEscalation)
            .where(TaskEscalation.task_id == task_id, TaskEscalation.resolved_at.is_(None))
            .order_by(TaskEscalation.raised_at.desc(), TaskEscalation.id.desc())
        )
    ).scalars()
    return sorted(rows, key=lambda e: not EscalationReason(e.reason).stops_models)


async def open_for(session: AsyncSession, *, task_id: uuid.UUID) -> TaskEscalation | None:
    """The open escalation that weighs most on the task, or None: one that
    stops the models before one that does not."""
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
    who it waits for (theory/Escalate.sym, MHIDE, MHOME and MPURGE)."""
    if not (await caller_svc.current(session)).is_model:
        return
    esc = await open_for(session, task_id=task_id)
    if esc is not None and EscalationReason(esc.reason).stops_models:
        raise ConflictError(MessageCode.TASK_ESCALATED, reason=esc.reason)


async def _raise(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    task_id: uuid.UUID,
    reason: EscalationReason,
    proposal: str | None,
    detail: dict[str, Any],
    worker_id: uuid.UUID | None,
) -> TaskEscalation:
    """Open an escalation of this reason, or return the one of this reason
    already open. Another reason open meanwhile is left as it is: each
    reason is its own question, answered on its own (``resolve``)."""
    existing = await _open_of(session, task_id=task_id, reason=reason)
    if existing is not None:
        return existing
    caller = await caller_svc.current(session)
    work_round = (
        await session.execute(select(Task.work_round).where(Task.id == task_id))
    ).scalar_one()
    esc = TaskEscalation(
        org_id=org_id,
        task_id=task_id,
        reason=reason.value,
        proposal=proposal,
        detail=detail,
        work_round=work_round,
        # No actor: the sweep ending a possession nobody renewed.
        raised_by_identity_id=(
            await workers_svc.caller_identity(
                session, org_id=org_id, actor_id=actor_id, token_id=caller.token_id
            )
            if actor_id is not None
            else None
        ),
        worker_id=worker_id,
    )
    session.add(esc)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task_id,
        action="escalate",
        diff={"escalation_id": str(esc.id), "reason": reason.value, **detail},
    )
    return esc


async def failures_since_last(session: AsyncSession, *, task_id: uuid.UUID) -> int:
    """Send-backs from a checking station since the task last came back to
    a person (any reason that stops the models) or, once that was resolved,
    since the person decided; since it was created when it never came back.
    A send-back a person makes while the task waits is counted until they
    decide, and not after: the decision is what the agents carry on from
    (theory/Escalate.sym, PRES). ``unattributed`` restarts no count: it
    stops nobody and nobody decides it, it only ends with the round."""
    last = (
        select(func.max(func.coalesce(TaskEscalation.resolved_at, TaskEscalation.raised_at)))
        .where(TaskEscalation.task_id == task_id, TaskEscalation.reason.in_(STOPPING_REASONS))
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
    proposal: str | None,
    worker_id: uuid.UUID | None,
) -> TaskEscalation | None:
    """Escalate on the check just recorded, when it is the send-back that
    reaches the workflow's threshold or one that blames the specification.
    An agent sending the work back that far writes the proposal the person
    decides on; without one the move is refused (``proposal_missing``)."""
    proposal = _proposal(proposal)
    if verification.outcome != VerificationOutcome.todo.value:
        if proposal is not None:
            raise _invalid("proposal_not_asked")
        return None
    workflow = await wf.effective_workflow_for_task(session, org_id, task_id)
    threshold = workflow.escalate_after_failures
    failures = await failures_since_last(session, task_id=task_id)
    reason: EscalationReason | None = None
    if verification.cause == FailureCause.spec.value:
        reason = EscalationReason.spec
    elif failures >= threshold:
        reason = EscalationReason.rounds
    if reason is None:
        if proposal is not None:
            raise _invalid("proposal_not_asked")
        return None
    if proposal is None and (await caller_svc.current(session)).is_model:
        raise _invalid("proposal_missing")
    return await _raise(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        reason=reason,
        proposal=proposal,
        detail={
            "failures": failures,
            "threshold": threshold,
            "verification_id": str(verification.id),
        },
        worker_id=worker_id,
    )


@dataclass(frozen=True, slots=True)
class Spend:
    tokens: int
    credits: Decimal
    seconds: int


async def spent(session: AsyncSession, *, task_id: uuid.UUID) -> Spend:
    """What the task's possessions cost: the tokens and credits their
    holders reported, and the seconds the server measured, a possession
    still held counted up to now (second verification of task f17b0650: a
    holder that renewed forever never ended one, and was never counted)."""
    tokens, credits, seconds = (
        await session.execute(
            select(
                func.coalesce(func.sum(TaskLease.cost_tokens), 0),
                func.coalesce(func.sum(TaskLease.cost_credits), 0),
                func.coalesce(
                    func.sum(
                        func.extract(
                            "epoch",
                            func.coalesce(TaskLease.released_at, func.now())
                            - TaskLease.acquired_at,
                        )
                    ),
                    0,
                ),
            ).where(TaskLease.task_id == task_id)
        )
    ).one()
    return Spend(tokens=int(tokens), credits=Decimal(credits), seconds=int(seconds))


async def renewal_over_budget(
    session: AsyncSession, *, lease: TaskLease, until: dt.datetime
) -> dict[str, Any] | None:
    """Whether holding ``lease`` until ``until`` would take the task past its
    budget in seconds: the seconds of its other possessions and this one's
    from its take to the new deadline. What a renewal, or a holder taking
    again what it holds, is refused on (``task_leases.renew``,
    ``task_leases.acquire``). The detail of the escalation, or None."""
    budget = (
        await session.execute(select(Task.budget_seconds).where(Task.id == lease.task_id))
    ).scalar_one()
    if budget is None:
        return None
    others = (
        await session.execute(
            select(
                func.coalesce(
                    func.sum(
                        func.extract(
                            "epoch",
                            func.coalesce(TaskLease.released_at, func.now())
                            - TaskLease.acquired_at,
                        )
                    ),
                    0,
                )
            ).where(TaskLease.task_id == lease.task_id, TaskLease.id != lease.id)
        )
    ).scalar_one()
    would = int(others) + int((until - lease.acquired_at).total_seconds())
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

    worker_id = lease.holder_worker_id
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
        proposal=None,
        detail=detail,
        worker_id=worker_id,
    )
    escalation_id = str(esc.id)
    await tenant_checkpoint(session)
    raise ConflictError(MessageCode.LEASE_BUDGET_SPENT, escalation_id=escalation_id)


def _exhausted(task: Task, spend: Spend) -> dict[str, Any] | None:
    over: dict[str, Any] = {}
    if task.budget_tokens is not None and spend.tokens >= task.budget_tokens:
        over["tokens"] = {"spent": spend.tokens, "budget": task.budget_tokens}
    if task.budget_credits is not None and spend.credits >= task.budget_credits:
        over["credits"] = {"spent": str(spend.credits), "budget": str(task.budget_credits)}
    if task.budget_seconds is not None and spend.seconds >= task.budget_seconds:
        over["seconds"] = {"spent": spend.seconds, "budget": task.budget_seconds}
    return over or None


async def after_spend(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    task_id: uuid.UUID,
    worker_id: uuid.UUID | None,
    proposal: str | None = None,
    ends_work: bool = False,
) -> TaskEscalation | None:
    """Escalate when the task's spend has reached its budget, after a move
    or a release ended a possession. A move that ends the work escalates
    nothing: there is nothing left to spend on."""
    if ends_work:
        return None
    task = (await session.execute(select(Task).where(Task.id == task_id))).scalar_one()
    if task.budget_tokens is None and task.budget_credits is None and task.budget_seconds is None:
        return None
    over = _exhausted(task, await spent(session, task_id=task_id))
    if over is None:
        return None
    return await _raise(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        reason=EscalationReason.budget,
        proposal=_proposal(proposal),
        detail={"over": over},
        worker_id=worker_id,
    )


async def sync_unattributed(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, task_id: uuid.UUID
) -> TaskEscalation | None:
    """Keep ``unattributed`` open exactly while the task sits in a checking
    station in a round only a person may close
    (``task_leases.round_needs_person``: a model whose principal nobody
    named worked in it, so no model checks it). Called after every change
    of the task's state and of its state's flags. Returns the escalation
    open now, or None.

    Opened, it tells the person: without it the task sat in the station,
    handed to no checker by the queue and refused to every model by the
    close, and nothing told the person (sixth verification of tasks
    b871a510 and f17b0650). Nobody resolves it, so answering another
    question cannot hide it (seventh verification of task f17b0650): it
    ends with the round, when a person closes the task or the task leaves
    the station, whoever moves it out (``end_unattributed``)."""
    from mycelium_core.models.workflow import WorkflowState
    from mycelium_core.services import task_leases as leases_svc

    in_station, needs_person, state_name = (
        await session.execute(
            select(WorkflowState.checks_work, leases_svc.round_needs_person(), WorkflowState.name)
            .select_from(Task)
            .join(WorkflowState, WorkflowState.id == Task.state_id)
            .where(Task.id == task_id)
        )
    ).one()
    if not (in_station and needs_person):
        await end_unattributed(
            session, org_id=org_id, actor_id=actor_id, task_id=task_id, state_name=state_name
        )
        return None
    return await _raise(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        reason=EscalationReason.unattributed,
        proposal=None,
        detail={},
        worker_id=None,
    )


async def escalate(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    reason: EscalationReason,
    proposal: str,
    worker_id: uuid.UUID | None = None,
) -> TaskEscalation:
    """Send the task back to a person, with a proposal: the agent would cut,
    split or drop it (``scope``), or finds its acceptance ambiguous or
    contradictory (``spec``). Ends the caller's own possession of it, since
    nothing more is to be done until the person decides. The thresholds
    (``rounds``, ``budget``) are the server's to raise, not a caller's."""
    from mycelium_core.models.task_lease import LeaseRelease
    from mycelium_core.services import task_leases as leases_svc

    await require_role(session, org_id, actor_id, Role.member)
    if reason not in (EscalationReason.scope, EscalationReason.spec):
        raise _invalid("reason_is_the_servers")
    text = _proposal(proposal)
    if text is None:
        raise _invalid("proposal_missing")
    task = await leases_svc._lock_task(session, task_id)
    if task is None or task.org_id != org_id or task.deleted_at is not None:
        raise NotFoundError(MessageCode.TASK_NOT_FOUND)
    open_now = await open_for(session, task_id=task_id)
    if open_now is not None and EscalationReason(open_now.reason).stops_models:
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
            )
    return await _raise(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        reason=reason,
        proposal=text,
        detail={},
        worker_id=worker_id,
    )


async def _require_person(session: AsyncSession) -> caller_svc.Caller:
    caller = await caller_svc.current(session)
    if not caller.is_person:
        raise ForbiddenError(MessageCode.TASK_ESCALATION_PERSON_ONLY)
    return caller


async def resolve(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    resolution: str,
    reason: EscalationReason | None = None,
) -> TaskEscalation:
    """A person's decision on one reason the task waits for: ``reason``, or
    the only one open. Only a person: the escalation exists because the
    agents may not decide this. The other reasons stay open, each its own
    question; with several open and none named the decision is refused
    (``reason_ambiguous``) rather than given to one the person did not mean.
    ``unattributed`` is not decided: it ends with the round
    (``sync_unattributed``), so it is refused (``ends_with_the_round``)."""
    await require_role(session, org_id, actor_id, Role.member)
    caller = await _require_person(session)
    text = resolution.strip()
    if not text:
        raise _invalid("resolution_missing")
    if reason is EscalationReason.unattributed:
        raise _invalid("ends_with_the_round")
    found = [
        e
        for e in await open_all(session, task_id=task_id)
        if EscalationReason(e.reason).stops_models and (reason is None or e.reason == reason.value)
    ]
    if not found:
        raise _invalid("not_waiting")
    if len(found) > 1:
        raise _invalid("reason_ambiguous")
    esc = found[0]
    return await _close(
        session, org_id=org_id, actor_id=actor_id, esc=esc, resolution=text, caller=caller
    )


async def _close(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    esc: TaskEscalation,
    resolution: str,
    caller: caller_svc.Caller,
) -> TaskEscalation:
    esc.resolved_at = (await session.execute(select(func.now()))).scalar_one()
    esc.resolved_by_identity_id = await workers_svc.caller_identity(
        session, org_id=org_id, actor_id=actor_id, token_id=caller.token_id
    )
    esc.resolution = resolution
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=esc.task_id,
        action="resolve_escalation",
        diff={"escalation_id": str(esc.id), "reason": esc.reason},
    )
    return esc


async def resolve_by_move(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    into_state: str,
) -> TaskEscalation | None:
    """A person moving a waiting task into a state that ends the work has
    decided every question open on it: the move is the resolution of each.
    Any other move by a person leaves the task waiting, and a model's is
    refused before it gets here. Returns the last one closed."""
    caller = await caller_svc.current(session)
    if not caller.is_person:
        return None
    closed = None
    for esc in await open_all(session, task_id=task_id):
        closed = await _close(
            session,
            org_id=org_id,
            actor_id=actor_id,
            esc=esc,
            resolution=f"moved to {into_state}",
            caller=caller,
        )
    return closed


async def end_unattributed(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    state_name: str,
) -> TaskEscalation | None:
    """End the task's open ``unattributed`` escalation, if any, because its
    round ended: the task is no longer in a checking station, closed by a
    person or moved out by whoever moved it. Written as ended by the mover,
    with the state the task reached: nobody decided it, the round is over.
    Returns it, or None when none was open."""
    esc = await _open_of(session, task_id=task_id, reason=EscalationReason.unattributed)
    if esc is None:
        return None
    return await _close(
        session,
        org_id=org_id,
        actor_id=actor_id,
        esc=esc,
        resolution=f"the round ended: moved to {state_name}",
        caller=await caller_svc.current(session),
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
    below what was already spent sends the task back at once."""
    await require_role(session, org_id, actor_id, Role.member)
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
    await after_spend(session, org_id=org_id, actor_id=actor_id, task_id=task_id, worker_id=None)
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
    return State(
        escalations=list(rows),
        threshold=workflow.escalate_after_failures,
        failures=await failures_since_last(session, task_id=task_id),
        budget_tokens=task.budget_tokens,
        budget_credits=task.budget_credits,
        budget_seconds=task.budget_seconds,
        spend=await spent(session, task_id=task_id),
    )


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
    from mycelium_core.models.workflow import WorkflowDefinition

    await require_role(session, org_id, actor_id, Role.admin)
    await _require_person(session)
    if failures < 1:
        raise _invalid("threshold_below_one")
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
