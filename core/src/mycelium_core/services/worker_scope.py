"""Which workspaces a background job opens a tenant session in, and as whom.

The worker sees nothing of a workspace until it narrows to it with
``tenant_session``, and a tenant session needs a member to stand in. The
enumeration tables (``organizations``, ``memberships``) are readable by a
system session with no current org (migration 0029), so this is the one read
that may run before the worker is inside any workspace.

Shared by the jobs that dequeue per workspace (the pull sync, the router of
inbound connectors). The member only sets the session's tenant: those jobs
then act as the person each row names, never as the member returned here.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from mycelium_core.db import admin_session
from mycelium_core.models.membership import Membership, Role
from mycelium_core.models.organization import Organization


async def workspaces_with_owner() -> list[tuple[uuid.UUID, uuid.UUID]]:
    """(org, its earliest owner) for every workspace that has an owner. A
    workspace without one has nobody to open a session as and is left out."""
    async with admin_session() as s:
        orgs = (await s.execute(select(Organization.id).order_by(Organization.id))).scalars().all()
        out: list[tuple[uuid.UUID, uuid.UUID]] = []
        for org_id in orgs:
            member = (
                await s.execute(
                    select(Membership.user_id)
                    .where(Membership.org_id == org_id, Membership.role == Role.owner)
                    .order_by(Membership.created_at, Membership.user_id)
                    .limit(1)
                )
            ).scalar_one_or_none()
            if member is not None:
                out.append((org_id, member))
        return out


__all__ = ["workspaces_with_owner"]
