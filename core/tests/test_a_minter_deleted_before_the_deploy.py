"""The capability migration, on a grant whose minter was deleted before it.

Before that migration, deleting an assistant cascaded to its agent tokens and emptied
``capability_tokens.minted_by_agent_token_id`` (SET NULL), so nothing on the
grant said an agent had made it. Filling ``minted_by_agent`` from that id
alone read such a grant as a person's, and it stayed valid after the deploy
(verification of 2026-12-08, observation O3). The mint's audit record still
names the minting token as its actor subject; the migration reads it.

Observed failing with the backfill from the audit record removed (the agent
grant authenticated after the upgrade, ``minted_by_agent`` false).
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


async def _grant(org: uuid.UUID, user: uuid.UUID, minter: uuid.UUID | None) -> str:
    async with tenant_session(
        str(org),
        str(user),
        actor_kind="human_api",
        actor_subject_id=str(minter) if minter else None,
    ) as s:
        res = await cap_svc.mint(
            s,
            org_id=org,
            actor_id=user,
            action=cap_svc.ACTION_ATTACHMENT_READ,
            resource_kind=cap_svc.RESOURCE_NOTE,
            resource_id=uuid.uuid4(),
        )
    return res.raw


def _h(raw: str) -> bytes:
    return hashlib.sha256(raw.encode()).digest()


@pytest.mark.usefixtures("own_migrated_database")
async def test_a_grant_whose_minter_was_deleted_before_the_migration_is_dead_after_it() -> None:
    sync_url = os.environ["MYCELIUM_DATABASE_URL_SYNC"]
    async with admin_session() as s:
        r = await signup(
            s, email=f"{uuid.uuid4().hex[:8]}@x.test", password="pw-strong-123", org_name="O3"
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
    by_agent = await _grant(org, user, token)
    by_person = await _grant(org, user, None)

    engine = sa.create_engine(sync_url, future=True)
    try:
        await asyncio.to_thread(_alembic, "downgrade", "0111")
        with engine.begin() as conn:
            # Deleted the way it was before the migration: the assistant goes, its
            # tokens cascade, the grant's reference is emptied.
            conn.execute(text("DELETE FROM ai_assistants WHERE id = :a"), {"a": assistant})
            emptied = conn.execute(
                text(
                    "SELECT minted_by_agent_token_id FROM capability_tokens WHERE token_hash = :h"
                ),
                {"h": _h(by_agent)},
            ).scalar_one()
        assert emptied is None

        await asyncio.to_thread(_alembic, "upgrade", "head")
        with engine.connect() as conn:
            answers = {
                name: conn.execute(
                    text("SELECT count(*) FROM authenticate_capability_token(:h)"),
                    {"h": _h(raw)},
                ).scalar_one()
                for name, raw in (("agent", by_agent), ("person", by_person))
            }
            flagged = dict(
                conn.execute(
                    text(
                        "SELECT token_hash = :a, minted_by_agent FROM capability_tokens "
                        "WHERE token_hash IN (:a, :p)"
                    ),
                    {"a": _h(by_agent), "p": _h(by_person)},
                ).all()
            )
        assert answers == {"agent": 0, "person": 1}
        assert flagged == {True: True, False: False}
    finally:
        engine.dispose()
