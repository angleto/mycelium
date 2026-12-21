"""Remote MCP servers a person connects Mycelium to (docs/adr/0095).

A thin adapter over ``services/mcp_connections``. The management routes are
for a person in the app, never for an agent token: connecting hands Mycelium a
credential at a third party, the same carve-out as the inbound connectors.

- ``GET  /mcp-connections``                   -> [McpConnectionOut] (the caller's own)
- ``POST /mcp-connections``                   -> McpConnectionConsentOut
- ``GET  /mcp-connections/{id}``              -> McpConnectionOut
- ``POST /mcp-connections/{id}/consent``      -> McpConnectionConsentOut (connect again)
- ``POST /mcp-connections/{id}/disconnect``   -> McpConnectionOut
- ``GET  /oauth/mcp/callback``                -> 302 to the settings page (public)

The callback is reached by the person's browser coming back from the remote
authorization server, without a session. What protects it: the ``state`` is
signed and expires in ten minutes, names one pending connection and carries a
nonce that connection holds and that the callback consumes, so a forged or
replayed state does nothing; a state is minted only by a member through the
authenticated ``POST`` routes, each of which is capped per person; and the
route is metered per network origin (below) like the other open endpoints.
It answers with a redirect carrying one outcome word, never a token, a code
or the remote's text.
"""

from __future__ import annotations

import datetime
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import AsyncIterator
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, Query, Request, Response
from starlette.responses import RedirectResponse

from mycelium_api.deps import TenantCtx, _resolve_issuer_client_ip, tenant_ctx
from mycelium_api.schemas import McpConnectionConsentOut, McpConnectionCreateIn, McpConnectionOut
from mycelium_api.step_keys import StepKeyRoute
from mycelium_core import public_origin
from mycelium_core.config import get_settings
from mycelium_core.models.mcp_connection import McpConnection
from mycelium_core.oauth.origin import origin_bucket
from mycelium_core.services import mcp_connections as svc

router = APIRouter(route_class=StepKeyRoute, tags=["mcp-connections"])


async def mcp_http() -> AsyncIterator[httpx.AsyncClient]:
    """The outbound client, one per request. The seam a test replaces with
    ``app.dependency_overrides``."""
    async with svc.default_http() as client:
        yield client


Http = Annotated[httpx.AsyncClient, Depends(mcp_http)]
Ctx = Annotated[TenantCtx, Depends(tenant_ctx, scope="function")]


def _out(row: McpConnection) -> McpConnectionOut:
    now = datetime.datetime.now(datetime.UTC)
    return McpConnectionOut(
        id=row.id,
        name=row.name,
        server_url=row.server_url,
        status=row.status,
        issuer=row.issuer,
        scope=row.scope,
        token_endpoint_auth_method=row.token_endpoint_auth_method,
        client_secret_expires_at=row.client_secret_expires_at,
        awaiting_consent=row.pending_expires_at is not None and row.pending_expires_at > now,
        connected_at=row.connected_at,
        last_refreshed_at=row.last_refreshed_at,
        last_error=row.last_error,
        created_at=row.created_at,
        version=row.version,
    )


def _redirect_uri(request: Request) -> str:
    return svc.callback_url(
        public_origin.issuer(request.headers, scheme=request.url.scheme, netloc=request.url.netloc)
    )


@router.get("/mcp-connections", response_model=list[McpConnectionOut])
async def list_connections(ctx: Ctx) -> list[McpConnectionOut]:
    rows = await svc.list_mine(ctx.session, org_id=ctx.org_id, actor_id=ctx.user_id)
    return [_out(r) for r in rows]


@router.post("/mcp-connections", response_model=McpConnectionConsentOut)
async def create_connection(
    body: McpConnectionCreateIn, request: Request, ctx: Ctx, http: Http
) -> McpConnectionConsentOut:
    """Discovers the server's authorization, registers Mycelium there and
    returns the URL to send the browser to. The connection exists from here,
    ``pending`` until the consent completes."""
    start = await svc.start_connection(
        ctx.session,
        http,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        name=body.name,
        server_url=body.server_url,
        redirect_uri=_redirect_uri(request),
    )
    return McpConnectionConsentOut(
        connection=_out(start.connection), authorize_url=start.authorize_url
    )


@router.get("/mcp-connections/{connection_id}", response_model=McpConnectionOut)
async def get_connection(connection_id: uuid.UUID, ctx: Ctx) -> McpConnectionOut:
    return _out(
        await svc.get_mine(
            ctx.session, org_id=ctx.org_id, actor_id=ctx.user_id, connection_id=connection_id
        )
    )


@router.post("/mcp-connections/{connection_id}/consent", response_model=McpConnectionConsentOut)
async def restart_consent(
    connection_id: uuid.UUID, request: Request, ctx: Ctx, http: Http
) -> McpConnectionConsentOut:
    """A new consent on the same connection. A grant that works keeps working
    until the new consent replaces it."""
    start = await svc.restart_consent(
        ctx.session,
        http,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        connection_id=connection_id,
        redirect_uri=_redirect_uri(request),
    )
    return McpConnectionConsentOut(
        connection=_out(start.connection), authorize_url=start.authorize_url
    )


@router.post("/mcp-connections/{connection_id}/disconnect", response_model=McpConnectionOut)
async def disconnect(connection_id: uuid.UUID, ctx: Ctx, http: Http) -> McpConnectionOut:
    """Revokes at the server when it offers revocation and forgets every
    secret. Idempotent; ``last_error`` is ``revocation_failed`` when the
    server did not confirm."""
    row = await svc.disconnect(
        ctx.session, http, org_id=ctx.org_id, actor_id=ctx.user_id, connection_id=connection_id
    )
    return _out(row)


@router.delete("/mcp-connections/{connection_id}", status_code=204)
async def delete_connection(connection_id: uuid.UUID, ctx: Ctx) -> Response:
    """Delete a disconnected connection (409 ``mcp_connection.not_disconnected``
    otherwise), so it does not stay as a dead row. Refused with 409
    ``mcp_connection.in_use`` while a live pull connector reads through it."""
    await svc.delete_disconnected(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.user_id, connection_id=connection_id
    )
    return Response(status_code=204)


# --- the public callback ------------------------------------------------------------

#: Callbacks one network origin may make per window, in this process. A person
#: completes one consent at a time; the bound is for a client hammering the
#: route. Per process, like the metadata-document meter (``oauth.cimd``): what
#: it protects is this process's time and connections, and a shared counter
#: would add a write to every request of an unauthenticated route.
CALLBACKS_PER_ORIGIN = 20
CALLBACK_WINDOW_SECONDS = 60.0
_MAX_TRACKED_ORIGINS = 10_000
_callbacks: OrderedDict[str, deque[float]] = OrderedDict()


def _admit_callback(origin: str | None, now: float) -> bool:
    """Charge one callback to ``origin``, or refuse. Nothing here awaits, so
    the check and the charge cannot interleave. An origin the server could
    not attribute shares one bucket: refusing it can only slow the callers
    nobody can tell apart, never lock out an attributed one."""
    key = origin or "unattributed"
    stamps = _callbacks.get(key)
    if stamps is None:
        stamps = deque()
        _callbacks[key] = stamps
        while len(_callbacks) > _MAX_TRACKED_ORIGINS:
            _callbacks.popitem(last=False)
    cutoff = now - CALLBACK_WINDOW_SECONDS
    while stamps and stamps[0] <= cutoff:
        stamps.popleft()
    if len(stamps) >= CALLBACKS_PER_ORIGIN:
        return False
    stamps.append(now)
    _callbacks.move_to_end(key)
    return True


def _settings_redirect(outcome: str) -> RedirectResponse:
    base = get_settings().frontend_base_url.rstrip("/")
    return RedirectResponse(url=f"{base}/settings/connections?mcp={outcome}", status_code=302)


@router.get("/oauth/mcp/callback", include_in_schema=False)
async def callback(
    request: Request,
    http: Http,
    state: Annotated[str, Query(max_length=4096)] = "",
    code: Annotated[str | None, Query(max_length=4096)] = None,
    error: Annotated[str | None, Query(max_length=256)] = None,
) -> RedirectResponse:
    if not _admit_callback(origin_bucket(_resolve_issuer_client_ip(request)), time.monotonic()):
        return _settings_redirect("busy")
    outcome = await svc.complete_consent(http, state=state, code=code, error=error)
    return _settings_redirect(outcome.value)


__all__ = ["router"]
