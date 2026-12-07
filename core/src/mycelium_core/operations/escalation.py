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
from mycelium_core.operations import Kind, OpCtx, operation
from mycelium_core.services import escalations as svc

TASKS = "tasks"


class EscalationOut(BaseModel):
    id: uuid.UUID
    task_id: uuid.UUID
    reason: str = Field(
        description=(
            "rounds, budget, spec, scope or unattributed. One escalation per reason; "
            "several may be open together. unattributed stops no agent and nobody "
            "resolves it: only a person can close the round, and it ends when the "
            "task is closed or leaves the checking station."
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


def _out(e: TaskEscalation) -> EscalationOut:
    return EscalationOut.model_validate(e, from_attributes=True)


class TaskEscalationsIn(BaseModel):
    task_id: uuid.UUID


class TaskBudgetOut(BaseModel):
    tokens: int | None
    credits: Decimal | None
    seconds: int | None


class EscalationStateOut(BaseModel):
    task_id: uuid.UUID
    waiting: bool = Field(
        description="An escalation that stops the agents is open (any reason but "
        "unattributed): no agent moves or takes the task."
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
    return EscalationStateOut(
        task_id=p.task_id,
        waiting=any(
            e.resolved_at is None and EscalationReason(e.reason).stops_models
            for e in st.escalations
        ),
        escalations=[_out(e) for e in st.escalations],
        failures=st.failures,
        threshold=st.threshold,
        budget=TaskBudgetOut(
            tokens=st.budget_tokens, credits=st.budget_credits, seconds=st.budget_seconds
        ),
        spent=TaskBudgetOut(
            tokens=st.spend.tokens, credits=st.spend.credits, seconds=st.spend.seconds
        ),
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
    it ends; no agent moves or takes it until a person resolves it. Sending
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
    return _out(esc)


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
)
async def resolve_escalation(ctx: OpCtx, p: ResolveIn) -> EscalationOut:
    """A person's decision on one reason a task waits for; once no reason
    that stops the agents is open, they may take it again. A person's act:
    no agent credential reaches it."""
    esc = await svc.resolve(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        task_id=p.task_id,
        resolution=p.resolution,
        reason=EscalationReason(p.reason) if p.reason is not None else None,
    )
    return _out(esc)


class SetBudgetIn(BaseModel):
    task_id: uuid.UUID
    tokens: int | None = Field(default=None, ge=0, description="Model tokens; null: no limit.")
    credits: Decimal | None = Field(
        default=None, ge=0, max_digits=14, decimal_places=4, description="Credits; null: no limit."
    )
    seconds: int | None = Field(default=None, ge=0, description="Seconds held; null: no limit.")


@operation(
    "tasks.set_budget",
    domain=TASKS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=SetBudgetIn,
    result=TaskBudgetOut,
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
    return TaskBudgetOut(
        tokens=task.budget_tokens, credits=task.budget_credits, seconds=task.budget_seconds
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
