"""Non-author check r3 of task 70138d5e: a lapse of the minter's authority
that happened before migration 0112 is invisible to its backfill.

0112 backfills ``authority_since`` with ``created_at`` for every source live
at the upgrade. A source that lapsed and came back while no trigger recorded
it (before the first deploy, or between a downgrade to 0111 and the upgrade
again) is read as live without a break since its creation, so a grant minted
before the lapse is accepted after the upgrade: ADR-0108 decision 4
("reactivation does not bring old grants back") does not hold for it, and the
ADR's Limits name only the deleted-minter case of pre-0112 history.

Observed failing at d067592b: for each source below the grant minted before
the lapse authenticates after the upgrade (count 1, expected 0). Written by
the non-author checker; it asserts the decision of the ADR, not a fix.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy import text
from tests_helpers import seed_ai_assistant_identity

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.membership import Role
from mycelium_core.services import agent_tokens as at_svc
from mycelium_core.services import capability_tokens as cap_svc
from mycelium_core.services.auth import signup


def _alembic(step: str, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    getattr(command, step)(
        Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), revision
    )


def _h(raw: str) -> bytes:
    return hashlib.sha256(raw.encode()).digest()


# The lapse and the return, written at 0111 where no trigger sees them.
_LAPSES = {
    "assistant": (
        "UPDATE ai_assistants SET is_active = false WHERE id = :a",
        "UPDATE ai_assistants SET is_active = true WHERE id = :a",
    ),
    "token": (
        "UPDATE agent_tokens SET revoked_at = now() WHERE id = :t",
        "UPDATE agent_tokens SET revoked_at = NULL WHERE id = :t",
    ),
    "person": (
        "UPDATE users SET is_active = false WHERE id = :u",
        "UPDATE users SET is_active = true WHERE id = :u",
    ),
    "membership": (
        "UPDATE memberships SET role = 'guest' WHERE user_id = :u AND org_id = :o",
        "UPDATE memberships SET role = 'owner' WHERE user_id = :u AND org_id = :o",
    ),
}


@pytest.mark.parametrize("source", sorted(_LAPSES))
@pytest.mark.usefixtures("own_migrated_database")
async def test_a_lapse_before_the_migration_does_not_revive_older_grants(source: str) -> None:
    sync_url = os.environ["MYCELIUM_DATABASE_URL_SYNC"]
    async with admin_session() as s:
        r = await signup(
            s, email=f"{uuid.uuid4().hex[:8]}@x.test", password="pw-strong-123", org_name="L"
        )
    org, user = r.org_id, r.user_id
    async with tenant_session(str(org), str(user)) as s:
        ident = await seed_ai_assistant_identity(
            s, org_id=org, user_id=user, label="a", scope=["notes:read"]
        )
        assert ident.ai_assistant_id is not None
        minted = await at_svc.mint(
            s,
            org_id=org,
            actor_id=user,
            name="agent",
            assistant_id=ident.ai_assistant_id,
            minimum_role=Role.member,
        )
    assistant, token = ident.ai_assistant_id, minted.token.id
    async with tenant_session(
        str(org), str(user), actor_kind="human_api", actor_subject_id=str(token)
    ) as s:
        raw = (
            await cap_svc.mint(
                s,
                org_id=org,
                actor_id=user,
                action=cap_svc.ACTION_ATTACHMENT_READ,
                resource_kind=cap_svc.RESOURCE_NOTE,
                resource_id=uuid.uuid4(),
            )
        ).raw

    engine = sa.create_engine(sync_url, future=True)
    try:
        await asyncio.to_thread(_alembic, "downgrade", "0111")
        params = {"a": assistant, "t": token, "u": user, "o": org}
        lapse, back = _LAPSES[source]
        with engine.begin() as conn:
            conn.execute(text(lapse), params)
        with engine.begin() as conn:
            conn.execute(text(back), params)
        await asyncio.to_thread(_alembic, "upgrade", "head")
        with engine.connect() as conn:
            accepted = conn.execute(
                text("SELECT count(*) FROM authenticate_capability_token(:h)"), {"h": _h(raw)}
            ).scalar_one()
        assert accepted == 0, f"a grant minted before the {source}'s lapse is accepted"
    finally:
        engine.dispose()
