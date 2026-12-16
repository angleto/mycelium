"""Schedule router: deterministic recompute, read, and per-task
scheduler-field write-back (FR-4, docs/adr/0004). Thin adapter; the
derived schedule is not under user optimistic concurrency (latest
recompute wins)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends

from mycelium_api.deps import TenantCtx, economic_grant, tenant_ctx
from mycelium_api.schemas import (
    RecomputeIn,
    RecomputeOut,
    ScheduleOut,
    TaskScheduleIn,
    VersionOut,
)
from mycelium_api.step_keys import StepKeyRoute
from mycelium_core.errors import NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.schedule import Schedule
from mycelium_core.services import scheduler as svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.economics import Economic, EconomicGrant

router = APIRouter(route_class=StepKeyRoute, tags=["schedule"])


def _out(s: Schedule, *, grant: EconomicGrant | None) -> ScheduleOut:
    return ScheduleOut(
        task_id=s.task_id,
        es=s.es,
        ef=s.ef,
        ls=s.ls,
        lf=s.lf,
        slack_minutes=s.slack_minutes,
        on_logical_critical_path=s.on_logical_critical_path,
        projected_cost=Economic.of(grant, s.projected_cost),
        estimate_missing=s.estimate_missing,
        dates_lower_bound=s.dates_lower_bound,
        due_margin_minutes=s.due_margin_minutes,
        scheduled_start=s.scheduled_start,
        scheduled_end=s.scheduled_end,
        assigned_executor_id=s.assigned_executor_id,
        unassignable=s.unassignable,
        unassignable_reason=s.unassignable_reason,
        computed_at=s.computed_at,
        input_fingerprint=s.input_fingerprint,
    )


@router.post("/schedule/recompute", response_model=RecomputeOut)
async def recompute(
    body: RecomputeIn,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> RecomputeOut:
    summary = await svc.recompute(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        project_tag_id=body.project_tag_id,
        as_of=body.as_of,
        policy=body.policy,
    )
    return RecomputeOut(
        count=summary.count,
        makespan_minutes=summary.makespan_minutes,
        projected_credit_cost=Economic.of(await economic_grant(ctx), summary.projected_credit_cost),
        policy=summary.policy,
        unassignable_count=summary.unassignable_count,
        unestimated_count=summary.unestimated_count,
        due_missed_count=summary.due_missed_count,
        dependencies_ignored=summary.dependencies_ignored,
    )


@router.get("/schedule", response_model=list[ScheduleOut])
async def list_schedule(
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
    project_tag_id: uuid.UUID | None = None,
) -> list[ScheduleOut]:
    rows = await svc.list_schedule(ctx.session, org_id=ctx.org_id, project_tag_id=project_tag_id)
    grant = await economic_grant(ctx)
    return [_out(s, grant=grant) for s in rows]


@router.get("/schedule/{task_id}", response_model=ScheduleOut)
async def get_schedule(
    task_id: uuid.UUID,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> ScheduleOut:
    row = await svc.get_schedule(ctx.session, org_id=ctx.org_id, task_id=task_id)
    if row is None:
        raise NotFoundError(MessageCode.TASK_NOT_FOUND)
    return _out(row, grant=await economic_grant(ctx))


@router.patch("/tasks/{task_id}/schedule", response_model=VersionOut)
async def set_task_schedule(
    task_id: uuid.UUID,
    body: TaskScheduleIn,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> VersionOut:
    values = body.model_dump(exclude_unset=True, exclude={"expected_version"})
    version = await tasks_svc.set_schedule_fields(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        task_id=task_id,
        expected_version=body.expected_version,
        values=values,
    )
    return VersionOut(id=task_id, version=version)
