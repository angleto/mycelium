"""The escalation operations on the registry (ADR-0068): a task returned to
a person as a decision, its budget, and the workflow's threshold of
send-backs (migration 0062, docs/adr/0104).

The thresholds are raised by the server on the moves that cross them
(``tasks.set_state``), never by an operation: an agent can escalate for
scope or spec, which only it can judge, and nothing else.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field

from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.models.escalation import EscalationReason, TaskEscalation
from mycelium_core.operations import Kind, OpCtx, Target, operation
from mycelium_core.operations.paging import decode_cursor, invalid, page
from mycelium_core.services import economics
from mycelium_core.services import escalations as svc
from mycelium_core.services.economics import Economic

TASKS = "tasks"


class EscalationOut(BaseModel):
    id: uuid.UUID
    task_id: uuid.UUID
    reason: str = Field(
        description=(
            "rounds, budget, spec or scope. One escalation per reason; several may "
            "be open together, and a person resolves each."
        )
    )
    proposal: str | None = Field(description="What the agent proposes the person decide.")
    detail: dict[str, Any] = Field(
        description="What the server measured: send-backs and threshold, or spend and budget."
    )
    work_round: int
    raised_by_identity_id: uuid.UUID | None
    worker_id: uuid.UUID | None
    raised_at: dt.datetime
    resolved_at: dt.datetime | None
    resolved_by_identity_id: uuid.UUID | None
    resolution: str | None


def _out(e: TaskEscalation, grant: economics.EconomicGrant | None) -> EscalationOut:
    out = EscalationOut.model_validate(e, from_attributes=True)
    out.detail = svc.visible_detail(out.detail, grant)
    return out


class TaskEscalationsIn(BaseModel):
    task_id: uuid.UUID


class TaskBudgetOut(BaseModel):
    # Tokens and credits are the owner's (docs/adr/0109), null for anyone else;
    # seconds are time, which every member reads.
    tokens: Economic[int]
    credits: Economic[Decimal]
    seconds: int | None


class EscalationStateOut(BaseModel):
    task_id: uuid.UUID
    waiting: bool = Field(
        description="An escalation is open: no agent moves, takes or edits the task; it comments."
    )
    round_is_a_persons: bool = Field(
        description="The task is in a round only a person may close, in a state that does "
        "not close the work: an agent whose principal nobody named worked in it. Agents may "
        "check the work and send it back, not close, reopen, delete or archive it. Read from "
        "the moves every time, never stored."
    )
    escalations: list[EscalationOut] = Field(description="Newest first.")
    failures: int = Field(description="Send-backs from a checking station since it last came back.")
    threshold: int = Field(description="Send-backs that bring it back (the workflow's).")
    budget: TaskBudgetOut = Field(description="What it may cost; null is no limit.")
    spent: TaskBudgetOut = Field(description="What its ended possessions cost.")


@operation(
    "tasks.escalations",
    domain=TASKS,
    kind=Kind.READ,
    access="tasks:read",
    params=TaskEscalationsIn,
    result=EscalationStateOut,
)
async def escalations(ctx: OpCtx, p: TaskEscalationsIn) -> EscalationStateOut:
    """Whether the task is waiting for a person's decision, and why: its
    escalations newest first, with the proposal and the person's resolution;
    the send-backs counted against the workflow's threshold; its budget
    against what it spent. A task waiting is not moved or taken by an agent."""
    st = await svc.state_of(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, task_id=p.task_id
    )
    grant = await ctx.economic_grant()
    return EscalationStateOut(
        task_id=p.task_id,
        waiting=any(e.resolved_at is None for e in st.escalations),
        round_is_a_persons=await svc.round_is_a_persons(ctx.session, task_id=p.task_id),
        escalations=[_out(e, grant) for e in st.escalations],
        failures=st.failures,
        threshold=st.threshold,
        budget=TaskBudgetOut(
            tokens=Economic.of(grant, st.budget_tokens),
            credits=Economic.of(grant, st.budget_credits),
            seconds=st.budget_seconds,
        ),
        spent=TaskBudgetOut(
            tokens=Economic.of(grant, st.spend.tokens),
            credits=Economic.of(grant, st.spend.credits),
            seconds=st.spend.seconds,
        ),
    )


class WaitingIn(BaseModel):
    limit: int = Field(default=100, ge=1, le=500)
    cursor: str | None = Field(
        None, description="The next_cursor the previous page gave; none starts at the oldest."
    )


class WaitingTaskOut(BaseModel):
    task_id: uuid.UUID
    title: str
    reasons: list[str] = Field(description="The escalations open on it, newest first.")
    round_is_a_persons: bool = Field(
        description="In a round only a person may close, in a state that does not close the "
        "work: no model closes, reopens, deletes or archives it."
    )
    is_archived: bool


class WaitingOut(BaseModel):
    tasks: list[WaitingTaskOut] = Field(description="Oldest task first.")
    total: int = Field(description="How many tasks wait for a person, over every page.")
    next_cursor: str | None = Field(
        None, description="Pass it as cursor for the next page; none when this is the last."
    )
    truncated: bool = Field(description="More tasks wait than this page lists.")


def _after(cursor: str | None) -> tuple[dt.datetime, uuid.UUID] | None:
    if cursor is None:
        return None
    try:
        at, tid = decode_cursor(cursor)
        return dt.datetime.fromisoformat(at), uuid.UUID(tid)
    except (ValueError, TypeError) as exc:
        raise invalid("tasks.waiting_for_person", "cursor") from exc


@operation(
    "tasks.waiting_for_person",
    domain=TASKS,
    kind=Kind.READ,
    access="tasks:read",
    params=WaitingIn,
    result=WaitingOut,
)
async def waiting_for_person(ctx: OpCtx, p: WaitingIn) -> WaitingOut:
    """Every task of the workspace that waits for a person: those with an
    escalation open, and those in a round only a person may close, in any
    state but one that closes the work. The second is read from the task's
    moves at every call, so it is listed for as long as it is true, whoever
    moved, edited the workflow, or restored the task. Oldest first, a page
    at a time: total says how many there are, next_cursor fetches the
    next page."""
    rows = await svc.waiting_for_a_person(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        limit=p.limit + 1,
        after=_after(p.cursor),
    )
    items, next_cursor, truncated = page(rows, p.limit, lambda r: [r[0].created_at, r[0].id])
    total = await svc.count_waiting_for_a_person(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id
    )
    return WaitingOut(
        tasks=[
            WaitingTaskOut(
                task_id=t.id,
                title=t.title,
                reasons=reasons,
                round_is_a_persons=person,
                is_archived=t.is_archived,
            )
            for t, reasons, person in items
        ],
        total=total,
        next_cursor=next_cursor,
        truncated=truncated,
    )


class EscalateIn(BaseModel):
    task_id: uuid.UUID
    reason: Literal["scope", "spec"] = Field(
        description="scope: the task would be cut, split or dropped, which is a person's "
        "decision. spec: its acceptance is ambiguous or contradictory."
    )
    proposal: str = Field(
        min_length=1,
        max_length=svc.PROPOSAL_MAX,
        description="What you propose the person decide, worked out: the cut, the split, the "
        "reading of the acceptance.",
    )
    worker_id: uuid.UUID | None = Field(
        default=None, description="Your worker (worker_open); its hold on the task ends."
    )


@operation(
    "tasks.escalate",
    domain=TASKS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=EscalateIn,
    result=EscalationOut,
)
async def escalate(ctx: OpCtx, p: EscalateIn) -> EscalationOut:
    """Send a task back to a person as a decision, with your proposal. Use it
    instead of cutting, splitting or dropping a task yourself (scope), or
    when its acceptance is ambiguous or contradictory (spec). Your hold on
    it ends; until a person resolves it no agent moves, takes or edits it,
    and what you have to add goes in a comment on the task. Sending
    work back too many times and running out of budget escalate on their
    own."""
    esc = await svc.escalate(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        task_id=p.task_id,
        reason=EscalationReason(p.reason),
        proposal=p.proposal,
        worker_id=p.worker_id,
    )
    return _out(esc, await ctx.economic_grant())


class ResolveIn(BaseModel):
    task_id: uuid.UUID
    resolution: str = Field(
        min_length=1, max_length=svc.PROPOSAL_MAX, description="What the person decided."
    )
    reason: Literal["rounds", "budget", "spec", "scope"] | None = Field(
        default=None,
        description="The reason decided; may be left out when only one is open. The "
        "others stay open.",
    )


@operation(
    "tasks.resolve_escalation",
    domain=TASKS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=ResolveIn,
    result=EscalationOut,
    targets=(Target("tasks", "task_id"),),
)
async def resolve_escalation(ctx: OpCtx, p: ResolveIn) -> EscalationOut:
    """A person's decision on one reason a task waits for; once none is
    open, agents may take it again. A person's act: no agent credential
    reaches it."""
    esc = await svc.resolve(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        task_id=p.task_id,
        resolution=p.resolution,
        reason=EscalationReason(p.reason) if p.reason is not None else None,
    )
    return _out(esc, await ctx.economic_grant())


class SetBudgetIn(BaseModel):
    task_id: uuid.UUID
    tokens: int | None = Field(default=None, ge=0, description="Model tokens; null: no limit.")
    credits: Decimal | None = Field(
        default=None, ge=0, max_digits=14, decimal_places=4, description="Credits; null: no limit."
    )
    seconds: int | None = Field(default=None, ge=0, description="Seconds held; null: no limit.")


async def _admit_set_budget(ctx: OpCtx, p: SetBudgetIn) -> None:
    await svc.admit_set_budget(ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id)


@operation(
    "tasks.set_budget",
    domain=TASKS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=SetBudgetIn,
    result=TaskBudgetOut,
    targets=(Target("tasks", "task_id"),),
    admit=_admit_set_budget,
)
async def set_budget(ctx: OpCtx, p: SetBudgetIn) -> TaskBudgetOut:
    """What a task's possessions may cost before it comes back to a person:
    tokens and credits as their holders report them, seconds held as the
    server measures them. Every limit is replaced; null clears it. A person's
    act."""
    task = await svc.set_budget(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        task_id=p.task_id,
        tokens=p.tokens,
        credits=p.credits,
        seconds=p.seconds,
    )
    grant = await ctx.economic_grant()
    return TaskBudgetOut(
        tokens=Economic.of(grant, task.budget_tokens),
        credits=Economic.of(grant, task.budget_credits),
        seconds=task.budget_seconds,
    )


class ThresholdIn(BaseModel):
    workflow_id: uuid.UUID
    failures: int = Field(
        ge=1, le=100, description="Send-backs from a checking station that bring a task back."
    )


class ThresholdOut(BaseModel):
    workflow_id: uuid.UUID
    failures: int


@operation(
    "tasks.set_escalation_threshold",
    domain=TASKS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=ThresholdIn,
    result=ThresholdOut,
    targets=(Target("workflow_defs", "workflow_id"),),
)
async def set_escalation_threshold(ctx: OpCtx, p: ThresholdIn) -> ThresholdOut:
    """How many times a workflow's tasks may be sent back from a checking
    station before one comes back to a person (3 by default). Part of the
    workflow, so a person's act, by an admin."""
    failures = await svc.set_threshold(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        workflow_id=p.workflow_id,
        failures=p.failures,
    )
    return ThresholdOut(workflow_id=p.workflow_id, failures=failures)


class DeadlinesIn(BaseModel):
    workflow_id: uuid.UUID
    at_risk_hours: int = Field(
        ge=1,
        le=svc.MAX_AT_RISK_HOURS,
        description="Hours an escalation stays open before its owner is told it is at risk.",
    )
    overdue_hours: int = Field(
        ge=2,
        le=svc.MAX_OVERDUE_HOURS,
        description="Hours before the owner is told the decision is late; more than at_risk_hours.",
    )


class DeadlinesOut(BaseModel):
    workflow_id: uuid.UUID
    at_risk_hours: int
    overdue_hours: int


@operation(
    "tasks.set_escalation_deadlines",
    domain=TASKS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=DeadlinesIn,
    result=DeadlinesOut,
    targets=(Target("workflow_defs", "workflow_id"),),
)
async def set_escalation_deadlines(ctx: OpCtx, p: DeadlinesIn) -> DeadlinesOut:
    """How long an escalation of a workflow's task may stay open before its
    owner is told it is at risk (24 hours by default) and then late (72).
    A deadline only notifies; it never resolves the decision. Part of the
    workflow, so a person's act, by an admin."""
    at_risk, overdue = await svc.set_deadlines(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        workflow_id=p.workflow_id,
        at_risk_hours=p.at_risk_hours,
        overdue_hours=p.overdue_hours,
    )
    return DeadlinesOut(workflow_id=p.workflow_id, at_risk_hours=at_risk, overdue_hours=overdue)
