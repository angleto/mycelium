"""Who may hand a client a connector over OAuth (docs/adr/0091).

A workspace owner may MANAGE another member's connector (rotate, revoke, see
its grants), but must not be able to hand a client the right to write as that
member: the grant would deliver notes signed by somebody who never consented.
Against the real engine, because the guard reads memberships under row-level
security.
"""

from __future__ import annotations

import uuid

import pytest

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import NotFoundError
from mycelium_core.models.membership import Membership, Role
from mycelium_core.services import ingest_connectors, ingest_oauth
from mycelium_core.services.auth import signup


async def _signup() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="Ingest",
        )
    return r.org_id, r.user_id


async def test_an_owner_manages_but_cannot_grant_a_members_connector() -> None:
    org, owner = await _signup()
    _, member = await _signup()
    async with tenant_session(str(org), str(owner)) as s:
        s.add(Membership(org_id=org, user_id=member, role=Role.member))
        await s.flush()
    async with tenant_session(str(org), str(member)) as s:
        made = await ingest_connectors.create(
            s, org_id=org, actor_id=member, name="Member's", source="zapier"
        )
        connector_id = made.connector.id

    async with tenant_session(str(org), str(owner)) as s:
        # Managing it is allowed...
        assert (
            await ingest_oauth.list_grants(s, org_id=org, actor_id=owner, connector_id=connector_id)
            == []
        )
        # ...handing it to a client is not.
        with pytest.raises(NotFoundError):
            await ingest_oauth.connector_for_consent(
                s, org_id=org, actor_id=owner, connector_id=connector_id
            )
    async with tenant_session(str(org), str(member)) as s:
        row = await ingest_oauth.connector_for_consent(
            s, org_id=org, actor_id=member, connector_id=connector_id
        )
        assert row.id == connector_id
