"""A person's decisions about tasks.

On the registry (ADR-0068, migration 0063, docs/adr/0102): recorded by a
person, read by anyone who reads the tasks, cited by an agent closing one of
them as not to be done.

Ending a dependency that holds a task back (docs/adr/0113, migration 0088):
no model ends a hold, and an agent handed a held-back task proposes the
release for the person to confirm (task c0010da1)."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Literal

from pydantic import BaseModel, Field

from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.models.person_decision import REASON_MAX, DecisionKind
from mycelium_core.operations import Kind, OpCtx, Target, operation
from mycelium_core.services import dependencies as dependencies_svc
from mycelium_core.services import person_decisions as svc

TASKS = "tasks"


class DecisionOut(BaseModel):
    id: uuid.UUID
    kind: str = Field(description="wontfix: the tasks are not to be done.")
    reason: str = Field(description="Why, in the person's words.")
    decided_by_identity_id: uuid.UUID | None
    created_at: dt.datetime
    revoked_at: dt.datetime | None = Field(
        None, description="When a person revoked it: from then on it closes nothing."
    )
    task_ids: list[uuid.UUID]


def _out(d: svc.Decision) -> DecisionOut:
    return DecisionOut(
        id=d.row.id,
        kind=d.row.kind,
        reason=d.row.reason,
        decided_by_identity_id=d.row.decided_by_identity_id,
        created_at=d.row.created_at,
        revoked_at=d.row.revoked_at,
        task_ids=d.task_ids,
    )


class DecideIn(BaseModel):
    kind: Literal["wontfix"] = Field(description="wontfix: the tasks are not to be done.")
    task_ids: list[uuid.UUID] = Field(min_length=1, max_length=svc.TASKS_MAX)
    reason: str = Field(min_length=1, max_length=REASON_MAX, description="Why.")


@operation(
    "tasks.decide",
    domain=TASKS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=DecideIn,
    result=DecisionOut,
    targets=(Target("tasks", "task_ids"),),
)
async def decide(ctx: OpCtx, p: DecideIn) -> DecisionOut:
    """A person decides about a set of tasks, with the reason: wontfix, they
    are not to be done. An agent checking one of them may then close it as
    wontfix citing this decision's id, in the round the task is in now: a
    reopen ends what the decision covers. A person's act: no agent
    credential reaches it."""
    d = await svc.decide(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        kind=DecisionKind(p.kind),
        task_ids=p.task_ids,
        reason=p.reason,
    )
    return _out(d)


class DecisionsIn(BaseModel):
    task_id: uuid.UUID


class DecisionsOut(BaseModel):
    decisions: list[DecisionOut] = Field(description="Newest first.")


@operation(
    "tasks.decisions",
    domain=TASKS,
    kind=Kind.READ,
    access="tasks:read",
    params=DecisionsIn,
    result=DecisionsOut,
)
async def decisions(ctx: OpCtx, p: DecisionsIn) -> DecisionsOut:
    """The decisions a person recorded about the task, newest first: the
    id an agent cites to close it as wontfix (decision_id)."""
    rows = await svc.about_task(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, task_id=p.task_id
    )
    return DecisionsOut(decisions=[_out(d) for d in rows])


class RevokeDecisionIn(BaseModel):
    decision_id: uuid.UUID


@operation(
    "tasks.revoke_decision",
    domain=TASKS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=RevokeDecisionIn,
    result=DecisionOut,
    targets=(Target("person_decisions", "decision_id"),),
)
async def revoke_decision(ctx: OpCtx, p: RevokeDecisionIn) -> DecisionOut:
    """A person withdraws a decision they or another person took: from now
    on no agent closes a task citing it. Once, and not undone. A person's
    act: no agent credential reaches it."""
    d = await svc.revoke(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, decision_id=p.decision_id
    )
    return _out(d)


class ReleaseDependencyHoldIn(BaseModel):
    dependency_id: uuid.UUID = Field(
        description="The dependency to end: an id from list_dependencies."
    )


class ReleaseDependencyHoldOut(BaseModel):
    dependency_id: uuid.UUID
    removed: bool = Field(description="True: the dependency is gone, and holds nothing back.")


async def _admit_release_hold(ctx: OpCtx, p: ReleaseDependencyHoldIn) -> None:
    """A dependency that does not exist is refused at the proposal, with the
    refusal its removal gives: a request the person could only see fail
    promises nothing."""
    await dependencies_svc.get_dependency(
        ctx.session, org_id=ctx.org_id, dependency_id=p.dependency_id
    )


@operation(
    "tasks.release_dependency_hold",
    domain=TASKS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=ReleaseDependencyHoldIn,
    result=ReleaseDependencyHoldOut,
    targets=(Target("task_dependencies", "dependency_id"),),
    admit=_admit_release_hold,
)
async def release_dependency_hold(
    ctx: OpCtx, p: ReleaseDependencyHoldIn
) -> ReleaseDependencyHoldOut:
    """Ends a dependency, releasing the successor it holds back from
    starting: the predecessor no longer has to finish (or start) first. A
    person's act: no model ends a hold on a task that has not started
    (task.hold.release), so an agent handed a held-back task proposes this
    for the person to confirm."""
    await dependencies_svc.remove_dependency(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        dependency_id=p.dependency_id,
    )
    return ReleaseDependencyHoldOut(dependency_id=p.dependency_id, removed=True)
