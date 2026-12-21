"""The enumeration a one-shot pass over every workspace starts from: each
workspace is listed once, with its owner to act as."""

from __future__ import annotations

import uuid

from mycelium_core.db import admin_session
from mycelium_core.every_workspace import workspaces_with_actor
from mycelium_core.services.auth import signup


async def _workspace() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        su = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="EVERY",
        )
    return su.org_id, su.user_id


async def test_every_workspace_is_listed_with_its_owner() -> None:
    a = await _workspace()
    b = await _workspace()
    got = await workspaces_with_actor()
    assert got[a[0]] == a[1]
    assert got[b[0]] == b[1]
