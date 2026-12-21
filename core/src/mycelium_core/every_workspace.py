"""Every workspace, with a user to act as: how a one-shot pass over all of
them (the @ migration of references, the backfill of the written-reference
projection) enters each one through its own tenant session, so row-level
security applies throughout.

``organizations`` and ``memberships`` are FORCE-RLS on the tenant GUCs, and
on managed Postgres nothing sees org-scoped rows without them, so they are
not listed directly: the ``users`` table is not org-scoped, and the SECURITY
DEFINER ``list_user_organizations`` (migration 0014) answers each user's
workspaces, as the workspace switcher asks it.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select, text

from mycelium_core.db import get_sessionmaker
from mycelium_core.models.user import User


async def workspaces_with_actor() -> dict[uuid.UUID, uuid.UUID]:
    """Every workspace mapped to a user to act as: an owner when there is
    one, so what the pass writes is attributed to the workspace's owner."""
    sm = get_sessionmaker()
    async with sm() as s, s.begin():
        user_ids = (await s.execute(select(User.id))).scalars().all()
        org_actor: dict[uuid.UUID, uuid.UUID] = {}
        owners: set[uuid.UUID] = set()
        for uid in user_ids:
            rows = (
                await s.execute(
                    text("SELECT org_id, role FROM list_user_organizations(:u)"), {"u": str(uid)}
                )
            ).all()
            for org_id, role in rows:
                if role == "owner" and org_id not in owners:
                    org_actor[org_id] = uid
                    owners.add(org_id)
                elif org_id not in owners and org_id not in org_actor:
                    org_actor[org_id] = uid
    return org_actor


__all__ = ["workspaces_with_actor"]
