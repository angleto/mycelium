"""Dependencies + graph router. Thin adapter over the service layer
(docs/adr/0001, 0004, FR-3)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy import or_

from mycelium_api.deps import TenantCtx, tenant_ctx
from mycelium_api.op_routes import bind_route
from mycelium_api.schemas import (
    DependencyCreateIn,
    GraphEdge,
    GraphNode,
    GraphOut,
)
from mycelium_api.step_keys import StepKeyRoute
from mycelium_core.models.dependency import TaskDependency
from mycelium_core.services import dependencies as svc
from mycelium_core.services import waits as waits_svc
from mycelium_core.services.waits import Wait

router = APIRouter(route_class=StepKeyRoute, tags=["dependencies"])

# A person ends a dependency that holds a task back (docs/adr/0113): the act
# an agent proposes over MCP, which the person runs here or by confirming it.
bind_route(
    router,
    "POST",
    "/dependencies/release-hold",
    "tasks.release_dependency_hold",
    name="release_dependency_hold",
)
bind_route(router, "GET", "/dependencies/ended", "connections.ended_waits", name="ended_waits")
bind_route(
    router,
    "POST",
    "/dependencies/restore",
    "connections.restore_dependency",
    name="restore_dependency",
)


@router.post("/dependencies", response_model=Wait)
async def add_dependency(
    body: DependencyCreateIn,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> Wait:
    d = await svc.add_dependency(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        predecessor_id=body.predecessor_id,
        successor_id=body.successor_id,
        type=body.type,
        reason=body.reason,
        lag_working_minutes=body.lag_working_minutes,
    )
    (wait,) = await waits_svc.read(ctx.session, org_id=ctx.org_id, where=TaskDependency.id == d.id)
    return wait


@router.delete(
    "/dependencies/{dependency_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_dependency(
    dependency_id: uuid.UUID,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> None:
    await svc.remove_dependency(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        dependency_id=dependency_id,
    )


@router.get("/dependencies", response_model=list[Wait])
async def list_dependencies(
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
    task_id: uuid.UUID | None = None,
) -> list[Wait]:
    return await waits_svc.read(
        ctx.session,
        org_id=ctx.org_id,
        where=None
        if task_id is None
        else or_(TaskDependency.predecessor_id == task_id, TaskDependency.successor_id == task_id),
    )


@router.get("/graph", response_model=GraphOut)
async def graph(
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
    project_tag_id: uuid.UUID | None = None,
) -> GraphOut:
    g = await svc.graph(ctx.session, org_id=ctx.org_id, project_tag_id=project_tag_id)
    return GraphOut(
        nodes=[GraphNode(**n) for n in g["nodes"]],
        edges=[GraphEdge(**e) for e in g["edges"]],
    )
