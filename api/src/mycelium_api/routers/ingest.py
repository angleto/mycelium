"""Inbound connectors: the delivery endpoint and the management routes (docs/adr/0086).

``POST /api/v1/ingest`` is what an external system calls, with its connector key
(``Authorization: Bearer mycelium_ck_...``) or the access token of an OAuth
grant on the connector (``mycelium_cat_...``, docs/adr/0091). One endpoint for
notes and tasks; the body says which. A thin adapter over
``services/ingest_connectors`` and ``services/ingest_oauth``.

The management routes are for a person in the app, never for an agent token:
creating or rotating a connector mints a credential, the same carve-out as
issuer keys and agent tokens.

- ``GET    /ingest-connectors``                 -> [IngestConnectorOut] (no key)
- ``POST   /ingest-connectors``                 -> IngestConnectorCreateOut (key once)
- ``POST   /ingest-connectors/pull``            -> IngestConnectorOut (docs/adr/0097, no key)
- ``POST   /ingest-connectors/{id}/sync``       -> IngestSyncOut ("Sync now")
- ``GET    /source-adapters``                   -> [SourceAdapterOut]
- ``PATCH  /ingest-connectors/{id}``            -> IngestConnectorOut
- ``POST   /ingest-connectors/{id}/rotate``     -> IngestConnectorCreateOut (new key once)
- ``POST   /ingest-connectors/{id}/revoke``     -> IngestConnectorOut
- ``GET    /ingest-connectors/{id}/oauth-grants``             -> [IngestOAuthGrantOut]
- ``POST   /ingest-connectors/{id}/oauth-grants/{gid}/revoke`` -> IngestOAuthGrantOut
"""

from __future__ import annotations

import datetime
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_api.deps import IngestKeyCtx, TenantCtx, ingest_key_ctx, tenant_ctx
from mycelium_api.schemas import (
    IngestConnectorCreateIn,
    IngestConnectorCreateOut,
    IngestConnectorOut,
    IngestConnectorUpdateIn,
    IngestDeliveryIn,
    IngestDeliveryOut,
    IngestOAuthGrantOut,
    IngestPullConnectorCreateIn,
    IngestSyncOut,
    IngestTakeoverLeftoverOut,
    IngestTakeoverTallyOut,
    SourceAdapterOut,
)
from mycelium_api.step_keys import StepKeyRoute
from mycelium_core.models.ingest_connector import (
    IngestConnector,
    IngestConnectorMode,
    IngestKind,
    SyncInterval,
    SyncOutcome,
)
from mycelium_core.models.ingest_oauth import IngestOAuthGrant
from mycelium_core.oauth.redirects import redirect_target
from mycelium_core.services import ingest_connectors as svc
from mycelium_core.services import ingest_oauth, source_sync, source_takeover
from mycelium_core.sources import adapters

router = APIRouter(route_class=StepKeyRoute, tags=["ingest"])


def _out(
    c: IngestConnector,
    tags: svc.ConnectorTags,
    tally: source_takeover.Tally | None = None,
    routes: list[uuid.UUID] | None = None,
) -> IngestConnectorOut:
    return IngestConnectorOut(
        id=c.id,
        name=c.name,
        source=c.source,
        accepted_kinds=[IngestKind(k) for k in c.accepted_kinds],
        default_project_tag_id=c.default_project_tag_id,
        default_tag_ids=list(tags.default),
        unplaced_tag_ids=list(tags.unplaced),
        acting_user_id=c.acting_user_id,
        mode=IngestConnectorMode(c.mode),
        prefix=f"{svc.RAW_PREFIX}{c.key_public_id}" if c.key_public_id else None,
        created_at=c.created_at,
        expires_at=c.expires_at,
        last_used_at=c.last_used_at,
        previous_key_expires_at=c.previous_key_expires_at,
        rotated_at=c.rotated_at,
        revoked_at=c.revoked_at,
        version=int(c.version),
        adapter=c.adapter,
        mcp_connection_id=c.mcp_connection_id,
        sync_interval=SyncInterval(c.sync_interval) if c.sync_interval else None,
        type_from_speakers=c.type_from_speakers if c.mode == "pull" else None,
        next_sync_at=c.next_sync_at,
        sync_running=c.sync_claimed_until is not None
        and c.sync_claimed_until > datetime.datetime.now(datetime.UTC),
        sync_started_at=c.sync_started_at,
        sync_requested_at=c.sync_requested_at,
        last_sync_at=c.last_sync_at,
        last_sync_outcome=SyncOutcome(c.last_sync_outcome) if c.last_sync_outcome else None,
        last_sync_error=c.last_sync_error,
        last_sync_counts=c.last_sync_counts,
        takes_over_connector_id=c.takes_over_connector_id,
        takeover=(
            IngestTakeoverTallyOut(
                adopted=tally.adopted,
                not_adopted=tally.not_adopted,
                leftovers=[
                    IngestTakeoverLeftoverOut(
                        note_id=x.note_id, title=x.title, external_ref=x.external_ref
                    )
                    for x in tally.leftovers
                ],
            )
            if tally is not None
            else None
        ),
        routing_enabled=c.routing_enabled,
        route_project_ids=list(routes or []),
    )


async def _one_out(session: AsyncSession, c: IngestConnector) -> IngestConnectorOut:
    tags = (await svc.tags_of(session, [c.id])).get(c.id, svc.ConnectorTags())
    routes = (await svc.route_projects_of(session, [c.id])).get(c.id)
    return _out(c, tags, (await source_takeover.tallies(session, [c])).get(c.id), routes)


async def _create_out(
    session: AsyncSession, c: IngestConnector, raw: str
) -> IngestConnectorCreateOut:
    return IngestConnectorCreateOut(**(await _one_out(session, c)).model_dump(), raw=raw)


@router.post("/api/v1/ingest", response_model=IngestDeliveryOut)
async def deliver(
    body: IngestDeliveryIn,
    ctx: Annotated[IngestKeyCtx, Depends(ingest_key_ctx, scope="function")],
) -> IngestDeliveryOut:
    """Create, or update, the note or task this ``external_ref`` stands for.
    ``outcome`` says which happened: ``created``, ``updated``, ``unchanged``
    (the same payload again: the first answer is replayed), ``kept_local_edits``
    (someone edited it in Mycelium since: their edit stays) or
    ``target_deleted`` (it was deleted in Mycelium and is not brought back) or
    ``erased`` (a person erased it: nothing is written, and nothing of this
    payload is kept)."""
    result = await svc.deliver(
        ctx.session,
        connector=ctx.connector,
        delivery=svc.Delivery(
            kind=body.kind,
            external_ref=body.external_ref,
            title=body.title,
            text=body.text,
            project_tag_id=body.project_tag_id,
            note_kind=body.note_kind,
            tags=tuple(body.tags),
            task=svc.TaskFields(
                due_date=body.due_date, importance=body.importance, urgency=body.urgency
            ),
        ),
    )
    return IngestDeliveryOut(
        item_id=result.item_id,
        kind=result.kind,
        external_ref=result.external_ref,
        target_id=result.target_id,
        outcome=result.outcome,
        project_tag_id=result.project_tag_id,
        routing_state=result.routing_state,
    )


@router.get("/ingest-connectors", response_model=list[IngestConnectorOut])
async def list_connectors(
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> list[IngestConnectorOut]:
    rows = await svc.list_connectors(ctx.session, org_id=ctx.org_id)
    tags = await svc.tags_of(ctx.session, [c.id for c in rows])
    tallies = await source_takeover.tallies(ctx.session, rows)
    routes = await svc.route_projects_of(ctx.session, [c.id for c in rows])
    return [
        _out(c, tags.get(c.id, svc.ConnectorTags()), tallies.get(c.id), routes.get(c.id))
        for c in rows
    ]


@router.post("/ingest-connectors", response_model=IngestConnectorCreateOut)
async def create_connector(
    body: IngestConnectorCreateIn,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> IngestConnectorCreateOut:
    """``raw`` is the only time the key is sent: copy it now."""
    res = await svc.create(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        name=body.name,
        source=body.source,
        accepted_kinds=[k.value for k in body.accepted_kinds],
        default_project_tag_id=body.default_project_tag_id,
        ttl_days=body.ttl_days,
        default_tag_ids=body.default_tag_ids,
        unplaced_tag_ids=body.unplaced_tag_ids,
    )
    return await _create_out(ctx.session, res.connector, res.raw)


@router.post("/ingest-connectors/pull", response_model=IngestConnectorOut)
async def create_pull_connector(
    body: IngestPullConnectorCreateIn,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> IngestConnectorOut:
    """A connector that reads from a source the person connected. No key: the
    first sync is queued at once, then it reads at ``sync_interval``. With
    ``takes_over_connector_id`` every sync first binds what that push
    connector delivered of the same source, so nothing arrives twice; a push
    connector another live pull connector already takes over answers 409
    ``ingest_connector.takeover_taken``."""
    row = await svc.create_pull(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        name=body.name,
        adapter=body.adapter,
        mcp_connection_id=body.mcp_connection_id,
        sync_interval=body.sync_interval,
        default_project_tag_id=body.default_project_tag_id,
        default_tag_ids=body.default_tag_ids,
        unplaced_tag_ids=body.unplaced_tag_ids,
        takes_over_connector_id=body.takes_over_connector_id,
        type_from_speakers=body.type_from_speakers,
    )
    return await _one_out(ctx.session, row)


@router.post("/ingest-connectors/{connector_id}/sync", response_model=IngestSyncOut)
async def sync_connector_now(
    connector_id: uuid.UUID,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> IngestSyncOut:
    """Ask for a sync now. One runs per connector at a time: while one runs,
    this answers ``running`` with its start instead of queueing another."""
    state = await source_sync.request_sync(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.user_id, connector_id=connector_id
    )
    return IngestSyncOut(state="running" if state.running else "queued", since=state.since)


@router.get("/source-adapters", response_model=list[SourceAdapterOut])
async def list_source_adapters(
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> list[SourceAdapterOut]:
    """The services a pull connector can read."""
    return [
        SourceAdapterOut(name=a.name, label=a.label)
        for a in sorted(adapters().values(), key=lambda a: a.name)
    ]


@router.patch("/ingest-connectors/{connector_id}", response_model=IngestConnectorOut)
async def update_connector(
    connector_id: uuid.UUID,
    body: IngestConnectorUpdateIn,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> IngestConnectorOut:
    row = await svc.update(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        connector_id=connector_id,
        expected_version=body.expected_version,
        name=body.name,
        source=body.source,
        accepted_kinds=[k.value for k in body.accepted_kinds]
        if body.accepted_kinds is not None
        else None,
        # A stated null clears the default project; an absent key leaves it.
        default_project_tag_id=body.default_project_tag_id
        if "default_project_tag_id" in body.model_fields_set
        else svc.UNCHANGED,
        default_tag_ids=body.default_tag_ids,
        unplaced_tag_ids=body.unplaced_tag_ids,
        sync_interval=body.sync_interval,
        type_from_speakers=body.type_from_speakers,
        routing_enabled=body.routing_enabled,
        route_project_ids=body.route_project_ids,
    )
    return await _one_out(ctx.session, row)


@router.post("/ingest-connectors/{connector_id}/rotate", response_model=IngestConnectorCreateOut)
async def rotate_connector_key(
    connector_id: uuid.UUID,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
    grace_seconds: Annotated[int | None, Query(ge=0)] = None,
) -> IngestConnectorCreateOut:
    """A new key, sent once. The old one keeps working for ``grace_seconds``
    (default from settings, 0 = it stops now) so the sender can be updated."""
    res = await svc.rotate(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        connector_id=connector_id,
        grace_seconds=grace_seconds,
    )
    return await _create_out(ctx.session, res.connector, res.raw)


@router.post("/ingest-connectors/{connector_id}/revoke", response_model=IngestConnectorOut)
async def revoke_connector(
    connector_id: uuid.UUID,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> IngestConnectorOut:
    """Both keys stop at once; what the connector delivered stays. Idempotent."""
    row = await svc.revoke(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.user_id, connector_id=connector_id
    )
    return await _one_out(ctx.session, row)


@router.delete("/ingest-connectors/{connector_id}", status_code=204)
async def delete_connector(
    connector_id: uuid.UUID,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> Response:
    """Delete a revoked connector (409 ``ingest_connector.not_revoked``
    otherwise). Its items go with it; the notes and tasks it delivered stay.
    A pull connector that took it over keeps what it bound and stops taking
    it over (docs/adr/0097)."""
    await svc.delete_revoked(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.user_id, connector_id=connector_id
    )
    return Response(status_code=204)


def _grant_out(g: IngestOAuthGrant) -> IngestOAuthGrantOut:
    return IngestOAuthGrantOut(
        id=g.id,
        client_id=g.client_id,
        client_name=g.client_name,
        redirect_target=redirect_target(g.redirect_uri),
        approved_by_id=g.approved_by_id,
        approved_at=g.approved_at,
        last_used_at=g.last_used_at,
        revoked_at=g.revoked_at,
        revoked_reason=g.revoked_reason,
    )


@router.get(
    "/ingest-connectors/{connector_id}/oauth-grants", response_model=list[IngestOAuthGrantOut]
)
async def list_oauth_grants(
    connector_id: uuid.UUID,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> list[IngestOAuthGrantOut]:
    """The clients delivering through this connector over OAuth, revoked
    ones included. Whoever may manage the connector."""
    rows = await ingest_oauth.list_grants(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.user_id, connector_id=connector_id
    )
    return [_grant_out(g) for g in rows]


@router.post(
    "/ingest-connectors/{connector_id}/oauth-grants/{grant_id}/revoke",
    response_model=IngestOAuthGrantOut,
)
async def revoke_oauth_grant(
    connector_id: uuid.UUID,
    grant_id: uuid.UUID,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> IngestOAuthGrantOut:
    """Stop one client: its tokens are deleted now, so its next delivery and
    its next refresh are refused. Idempotent."""
    row = await ingest_oauth.revoke_grant(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        connector_id=connector_id,
        grant_id=grant_id,
    )
    return _grant_out(row)
