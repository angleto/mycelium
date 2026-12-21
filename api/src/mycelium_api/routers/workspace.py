"""Workspace router: the user-facing name of the tenant.

Internally the tenant is still ``org`` (RLS unchanged, ADR-0015); the
rename lives in this adapter. ``/me`` is tenant-scoped. Listing and
creating workspaces is pre-tenant (authenticated by the user, no org
context yet): it powers the in-app switcher, so a user who belongs to
several workspaces never logs out to switch.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import select

from mycelium_api.deps import TenantCtx, current_user_id, economic_grant, tenant_ctx
from mycelium_api.schemas import (
    MemberAddIn,
    MemberOut,
    MemberRoleIn,
    TrashEmptyOut,
    WorkspaceCreateIn,
    WorkspaceOut,
    WorkspacePatchIn,
    WorkspaceSettings,
    WorkspaceSettingsIn,
    WorkspaceSummaryOut,
    WorkspaceVersionOut,
)
from mycelium_api.step_keys import StepKeyRoute
from mycelium_core.concurrency import optimistic_update
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session
from mycelium_core.errors import NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.membership import Role
from mycelium_core.models.organization import Organization
from mycelium_core.services import attachments as attachments_svc
from mycelium_core.services import (
    autonomous_budget,
    dispatch_loop,
    garden_delegation,
    memberships,
    trash,
)
from mycelium_core.services import memory as memory_svc
from mycelium_core.services.auth import (
    create_org_for_user,
    delete_org_for_user,
    list_user_orgs,
    set_workspace_personal,
    set_workspace_status,
)
from mycelium_core.services.economics import Economic
from mycelium_core.services.rbac import ensure_role, get_role

router = APIRouter(route_class=StepKeyRoute, prefix="/workspaces", tags=["workspaces"])


@router.get("", response_model=list[WorkspaceSummaryOut])
async def list_my_workspaces(
    user_id: Annotated[uuid.UUID, Depends(current_user_id)],
) -> list[WorkspaceSummaryOut]:
    """Workspaces the authenticated user belongs to (for the switcher)."""
    async with admin_session() as session:
        rows = await list_user_orgs(session, user_id=user_id)
    return [
        WorkspaceSummaryOut(id=r.id, name=r.name, role=r.role, status=r.status, personal=r.personal)
        for r in rows
    ]


@router.post("", response_model=WorkspaceOut)
async def create_my_workspace(
    body: WorkspaceCreateIn,
    user_id: Annotated[uuid.UUID, Depends(current_user_id)],
) -> WorkspaceOut:
    """Create an additional workspace (the caller becomes its owner).
    In-app, no re-auth."""
    async with admin_session() as session:
        ws_id = await create_org_for_user(session, user_id=user_id, name=body.name)
    return WorkspaceOut(id=ws_id, name=body.name, version=1)


@router.get("/me", response_model=WorkspaceOut)
async def get_my_workspace(
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> WorkspaceOut:
    result = await ctx.session.execute(select(Organization).where(Organization.id == ctx.org_id))
    org = result.scalar_one_or_none()
    if org is None:
        raise NotFoundError(MessageCode.ORG_NOT_FOUND)
    # my_role is the *raw* membership role (the entitlement ceiling),
    # not ctx.role (which is the possibly-downgraded effective role):
    # the SPA needs the ceiling to populate its "act as" switch. A
    # global admin acting on a workspace with no membership (sudo) is
    # reported as "owner".
    try:
        my_role = (await get_role(ctx.session, ctx.org_id, ctx.user_id)).value
    except NotFoundError:
        my_role = Role.owner.value
    settings_out = WorkspaceSettings.model_validate(org.settings or {})
    # The attachment cap is computed, not a raw bag field: surface the
    # EFFECTIVE value (override or config default, clamped) so the SPA
    # shows exactly what is enforced, plus the hard ceiling that bounds
    # the admin input.
    settings_out.attachment_max_bytes = await attachments_svc.effective_max_bytes(
        ctx.session, ctx.org_id
    )
    settings_out.attachment_max_bytes_ceiling = get_settings().attachment_max_bytes_ceiling
    grant = await economic_grant(ctx)
    settings_out.autonomous_daily_credit_cap = Economic.of(
        grant, float((org.settings or {}).get(autonomous_budget.DAILY_CAP_KEY, 0.0))
    )
    return WorkspaceOut(
        id=org.id,
        name=org.name,
        version=org.version,
        settings=settings_out,
        my_role=my_role,
        status=org.status,
        personal=org.personal_owner_id is not None,
        reads_economics=grant is not None,
    )


@router.get("/me/members", response_model=list[MemberOut])
async def list_workspace_members(
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> list[MemberOut]:
    """The workspace roster (any member). Powers the collaborators
    list and the SPA's "act as" switch."""
    rows = await memberships.list_members(ctx.session, org_id=ctx.org_id, actor_id=ctx.user_id)
    return [
        MemberOut(
            user_id=m.user_id,
            email=m.email,
            display_name=m.display_name,
            role=m.role,
            created_at=m.created_at,
        )
        for m in rows
    ]


@router.post("/me/members", response_model=list[MemberOut])
async def add_workspace_member(
    body: MemberAddIn,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> list[MemberOut]:
    """Add (or re-role) a collaborator by email. Requires the effective
    role owner (hardened model: only an owner manages members); the SQL
    re-checks (actor_id) atomically too."""
    ensure_role(ctx.role, Role.owner)
    await memberships.add_member(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        email=body.email,
        role=body.role,
    )
    return await list_workspace_members(ctx)


@router.patch("/me/members/{user_id}", response_model=list[MemberOut])
async def set_workspace_member_role(
    user_id: uuid.UUID,
    body: MemberRoleIn,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> list[MemberOut]:
    """Change a collaborator's role (effective role owner; SQL
    re-checks). Cannot demote the sole owner."""
    ensure_role(ctx.role, Role.owner)
    await memberships.set_member_role(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        target_user_id=user_id,
        role=body.role,
    )
    return await list_workspace_members(ctx)


@router.delete(
    "/me/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response
)
async def remove_workspace_member(
    user_id: uuid.UUID,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> Response:
    """Remove a collaborator (effective role owner; SQL re-checks).
    Cannot remove the sole owner."""
    ensure_role(ctx.role, Role.owner)
    await memberships.remove_member(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        target_user_id=user_id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/me/settings", response_model=WorkspaceVersionOut)
async def patch_my_workspace_settings(
    body: WorkspaceSettingsIn,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> WorkspaceVersionOut:
    """Per-workspace config (owner: privileged namespace write under
    the hardened model). Merges into the settings bag so a future key
    is not clobbered by an estimate-presets save."""
    ensure_role(ctx.role, Role.owner)
    result = await ctx.session.execute(select(Organization).where(Organization.id == ctx.org_id))
    org = result.scalar_one_or_none()
    if org is None:
        raise NotFoundError(MessageCode.ORG_NOT_FOUND)
    # Store the canonical Decimal string (JSONB has no decimal type):
    # round-tripping through float would render 1 as "1.0".
    merged = {
        **(org.settings or {}),
        "estimate_presets": [str(x) for x in body.estimate_presets],
    }
    # The autonomous-dispatch policy (docs/adr/0025 P5) is only written
    # when present (an estimate-presets save must not clobber it). The
    # service validates the enum (governance-default safe otherwise).
    if body.autonomous_dispatch is not None:
        merged[dispatch_loop.SETTINGS_KEY] = dispatch_loop.normalize_policy(
            body.autonomous_dispatch
        ).value
    # Memory-retrieval semantic floor (cosine 0..1). Only written when
    # present so an estimate-presets save doesn't clobber it; validated
    # in [0,1] by the schema.
    if body.retrieval_semantic_min_similarity is not None:
        merged[memory_svc.SEMANTIC_MIN_SIM_KEY] = body.retrieval_semantic_min_similarity
    # Grader/abstain floor (fused RRF; 0 = off). Only written when present;
    # validated in [0,1] by the schema.
    if body.retrieval_grader_min_rrf is not None:
        merged[memory_svc.GRADER_MIN_RRF_KEY] = body.retrieval_grader_min_rrf
    # Autonomous metabolism budget (WS-F5): kill-switch + daily spend cap.
    # Each written only when present (no estimate-presets clobber).
    if body.autonomous_jobs_enabled is not None:
        merged[autonomous_budget.ENABLED_KEY] = body.autonomous_jobs_enabled
    if body.autonomous_daily_credit_cap is not None:
        merged[autonomous_budget.DAILY_CAP_KEY] = body.autonomous_daily_credit_cap
    # Per-workspace buffered-attachment cap (bytes). Only written when
    # present; clamped to the runtime ceiling so the stored value never
    # exceeds what the in-memory buffered path can safely hold (the read
    # path re-clamps defensively).
    if body.attachment_max_bytes is not None:
        ceiling = get_settings().attachment_max_bytes_ceiling
        merged[attachments_svc.MAX_BYTES_KEY] = min(body.attachment_max_bytes, ceiling)
    # The garden decisions handed over to assistants (ADR-0076 phase B).
    # Only written when present; an unknown kind is refused, not dropped.
    # This route is a person's (owner, and closed to scoped credentials), so
    # an assistant cannot widen what it may decide.
    if body.garden_delegation is not None:
        merged[garden_delegation.SETTINGS_KEY] = garden_delegation.normalize(body.garden_delegation)
    new_version = await optimistic_update(
        ctx.session,
        Organization,
        pk=ctx.org_id,
        expected_version=body.expected_version,
        values={"settings": merged},
    )
    return WorkspaceVersionOut(id=ctx.org_id, version=new_version)


@router.patch("/me", response_model=WorkspaceVersionOut)
async def patch_my_workspace(
    body: WorkspacePatchIn,
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> WorkspaceVersionOut:
    # Renaming the namespace is a privileged write: owner only under
    # the hardened model.
    ensure_role(ctx.role, Role.owner)
    new_version = await optimistic_update(
        ctx.session,
        Organization,
        pk=ctx.org_id,
        expected_version=body.expected_version,
        values={"name": body.name},
    )
    return WorkspaceVersionOut(id=ctx.org_id, version=new_version)


@router.post("/me/trash/empty", response_model=TrashEmptyOut)
async def empty_workspace_trash(
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> TrashEmptyOut:
    """Permanently delete every soft-deleted task and note in the
    current workspace, plus every trashed note part (owner/admin only;
    the service re-checks)."""
    counts = await trash.empty_trash(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
    )
    return TrashEmptyOut(
        tasks=counts["tasks"],
        notes=counts["notes"],
        note_parts=counts["note_parts"],
    )


@router.delete(
    "/{workspace_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def delete_my_workspace(
    workspace_id: uuid.UUID,
    user_id: Annotated[uuid.UUID, Depends(current_user_id)],
) -> Response:
    """Hard-delete a workspace and all its tenant data (owner only;
    cannot delete the caller's only workspace). Pre-tenant: no org
    context, the switcher calls it directly."""
    async with admin_session() as session:
        await delete_org_for_user(session, user_id=user_id, org_id=workspace_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{workspace_id}/archive",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def archive_my_workspace(
    workspace_id: uuid.UUID,
    user_id: Annotated[uuid.UUID, Depends(current_user_id)],
) -> Response:
    """Hide a workspace from the switcher by default (owner/admin).
    Reversible via unarchive; the workspace stays fully usable."""
    async with admin_session() as session:
        await set_workspace_status(session, user_id=user_id, org_id=workspace_id, status="archived")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{workspace_id}/unarchive",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def unarchive_my_workspace(
    workspace_id: uuid.UUID,
    user_id: Annotated[uuid.UUID, Depends(current_user_id)],
) -> Response:
    """Restore an archived workspace to the default switcher view."""
    async with admin_session() as session:
        await set_workspace_status(session, user_id=user_id, org_id=workspace_id, status="active")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{workspace_id}/personal",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def mark_workspace_personal(
    workspace_id: uuid.UUID,
    user_id: Annotated[uuid.UUID, Depends(current_user_id)],
) -> Response:
    """Make this the owner's personal workspace (docs/adr/0101): from now
    on its owner is its only member and no account-wide credential reaches
    it. Owner only, and refused while anyone else is a member
    (``workspace.personal_not_sole``): marking removes nobody."""
    async with admin_session() as session:
        await set_workspace_personal(session, user_id=user_id, org_id=workspace_id, personal=True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete(
    "/{workspace_id}/personal",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
async def unmark_workspace_personal(
    workspace_id: uuid.UUID,
    user_id: Annotated[uuid.UUID, Depends(current_user_id)],
) -> Response:
    """Make it an ordinary workspace again: members can be added and
    account-wide credentials reach it. Owner only."""
    async with admin_session() as session:
        await set_workspace_personal(session, user_id=user_id, org_id=workspace_id, personal=False)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
