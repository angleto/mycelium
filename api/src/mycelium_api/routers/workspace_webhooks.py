"""Workspace webhooks: task and note events to an automation tool (ADR-0090).

The same endpoints, signature and delivery drain as the invoice webhooks of
ADR-0047, at workspace scope: an owner points Zapier, n8n, IFTTT or any HTTPS
receiver at the events of the workspace, optionally of some projects only.
REST + GUI only, never MCP: configuring where workspace data goes is a
person's decision (the same carve-out as issuer keys and agent tokens).
Owner-gated inside the service.

- GET    /webhook-endpoints                          -> [WebhookEndpointOut]
- POST   /webhook-endpoints                          -> WebhookEndpointCreateOut
- PATCH  /webhook-endpoints/{eid}                    -> WebhookEndpointOut
- POST   /webhook-endpoints/{eid}/rotate-secret      -> WebhookEndpointCreateOut
- DELETE /webhook-endpoints/{eid}                    -> 204 (revoke; ?hard=true purge)
- GET    /webhook-endpoints/{eid}/deliveries         -> [WebhookDeliveryOut]
- GET    /webhook-endpoints/event-types              -> [str]
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import select

from mycelium_api.deps import TenantCtx, tenant_ctx
from mycelium_api.routers.webhook_endpoints import _create_out, _delivery_out, _out
from mycelium_api.schemas import (
    WebhookDeliveryOut,
    WebhookEndpointCreateOut,
    WebhookEndpointOut,
    WebhookEndpointUpdateIn,
    WorkspaceWebhookIn,
)
from mycelium_api.step_keys import StepKeyRoute
from mycelium_core.errors import NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.webhook import WebhookEndpoint
from mycelium_core.services import webhooks as svc

router = APIRouter(route_class=StepKeyRoute, tags=["workspace-webhooks"])


async def _assert_workspace_scope(ctx: TenantCtx, endpoint_id: uuid.UUID) -> None:
    """An invoice endpoint is managed under its issuer profile, not here: 404
    rather than confirm it exists."""
    found = (
        await ctx.session.execute(
            select(WebhookEndpoint.id).where(
                WebhookEndpoint.id == endpoint_id,
                WebhookEndpoint.scope == svc.SCOPE_WORKSPACE,
            )
        )
    ).scalar_one_or_none()
    if found is None:
        raise NotFoundError(MessageCode.WEBHOOK_ENDPOINT_NOT_FOUND)


@router.get("/webhook-endpoints/event-types", response_model=list[str])
async def list_event_types(
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> list[str]:
    """The workspace event vocabulary, so the screen does not copy it."""
    del ctx  # authenticated and in a workspace; the list is the same for all
    return sorted(svc.WORKSPACE_EVENT_TYPES)


@router.get("/webhook-endpoints", response_model=list[WebhookEndpointOut])
async def list_endpoints(
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> list[WebhookEndpointOut]:
    """The workspace endpoints, newest first, active and revoked. No secret and
    no URL beyond its scheme and host."""
    rows = await svc.list_endpoints(ctx.session, org_id=ctx.org_id, scope=svc.SCOPE_WORKSPACE)
    return [_out(e) for e in rows]


@router.post("/webhook-endpoints", response_model=WebhookEndpointCreateOut)
async def create_endpoint(
    body: WorkspaceWebhookIn,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> WebhookEndpointCreateOut:
    """Create a workspace endpoint (owner only). ``secret`` is the only time the
    signing secret is sent: store it now."""
    res = await svc.create_endpoint(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        issuer_profile_id=None,
        scope=svc.SCOPE_WORKSPACE,
        name=body.name,
        url=body.url,
        event_types=body.event_types,
        project_tag_ids=body.project_tag_ids,
    )
    return _create_out(res.endpoint, res.secret)


@router.patch("/webhook-endpoints/{endpoint_id}", response_model=WebhookEndpointOut)
async def update_endpoint(
    endpoint_id: uuid.UUID,
    body: WebhookEndpointUpdateIn,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> WebhookEndpointOut:
    """Edit name, URL, events, projects or active (owner only). A changed URL is
    validated again (https, public unicast) and sealed."""
    await _assert_workspace_scope(ctx, endpoint_id)
    row = await svc.update_endpoint(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        endpoint_id=endpoint_id,
        name=body.name,
        url=body.url,
        event_types=body.event_types,
        active=body.active,
        project_tag_ids=body.project_tag_ids,
    )
    return _out(row)


@router.post(
    "/webhook-endpoints/{endpoint_id}/rotate-secret", response_model=WebhookEndpointCreateOut
)
async def rotate_secret(
    endpoint_id: uuid.UUID,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
    grace_seconds: Annotated[int, Query(ge=0)] = 0,
) -> WebhookEndpointCreateOut:
    """A new signing secret (owner only); ``grace_seconds`` keeps the previous
    one verifying while the receiver is updated."""
    await _assert_workspace_scope(ctx, endpoint_id)
    res = await svc.rotate_secret(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        endpoint_id=endpoint_id,
        grace_seconds=grace_seconds,
    )
    return _create_out(res.endpoint, res.secret)


@router.delete("/webhook-endpoints/{endpoint_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_endpoint(
    endpoint_id: uuid.UUID,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
    hard: Annotated[bool, Query()] = False,
) -> None:
    """Owner only. Default: revoke (stops deliveries, idempotent). ``hard=true``
    purges an endpoint already revoked."""
    await _assert_workspace_scope(ctx, endpoint_id)
    if hard:
        await svc.purge_endpoint(
            ctx.session, org_id=ctx.org_id, actor_id=ctx.user_id, endpoint_id=endpoint_id
        )
    else:
        await svc.revoke_endpoint(
            ctx.session, org_id=ctx.org_id, actor_id=ctx.user_id, endpoint_id=endpoint_id
        )


@router.get("/webhook-endpoints/{endpoint_id}/deliveries", response_model=list[WebhookDeliveryOut])
async def list_deliveries(
    endpoint_id: uuid.UUID,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[WebhookDeliveryOut]:
    """Recent deliveries, newest first: what the receiver was sent and answered."""
    await _assert_workspace_scope(ctx, endpoint_id)
    rows = await svc.list_deliveries(
        ctx.session, org_id=ctx.org_id, endpoint_id=endpoint_id, limit=limit
    )
    return [_delivery_out(d) for d in rows]


__all__ = ["router"]
