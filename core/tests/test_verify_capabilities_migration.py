"""Adversarial verification of the capability migration (task 70138d5e), on rows.

Down to 0116 and back up with grants, assistants and memberships in every
state the migration has to backfill: what the deploy does to grants that
already exist, and whether the downgrade keeps them.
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


async def _assistant(org: uuid.UUID, user: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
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
    return ident.ai_assistant_id, minted.token.id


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
async def test_down_and_up_with_rows() -> None:
    sync_url = os.environ["MYCELIUM_DATABASE_URL_SYNC"]
    async with admin_session() as s:
        r = await signup(
            s, email=f"{uuid.uuid4().hex[:8]}@x.test", password="pw-strong-123", org_name="MIG"
        )
    org, user = r.org_id, r.user_id
    live_a, live_t = await _assistant(org, user)
    dead_a, dead_t = await _assistant(org, user)
    by_person = await _grant(org, user, None)
    by_live = await _grant(org, user, live_t)
    by_dead = await _grant(org, user, dead_t)
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(
            text("UPDATE ai_assistants SET is_active = false WHERE id = :a"), {"a": dead_a}
        )

    engine = sa.create_engine(sync_url, future=True)
    try:
        await asyncio.to_thread(_alembic, "downgrade", "0116")
        with engine.connect() as conn:
            old = {
                name: conn.execute(
                    text("SELECT count(*) FROM authenticate_capability_token(:h)"),
                    {"h": _h(raw)},
                ).scalar_one()
                for name, raw in (("person", by_person), ("live", by_live), ("dead", by_dead))
            }
            cols = conn.execute(
                text(
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE column_name IN ('authority_since', 'minted_by_agent')"
                )
            ).scalar_one()
        # The old authenticator knows nothing of the minter: all three answer.
        assert old == {"person": 1, "live": 1, "dead": 1}
        assert cols == 0

        await asyncio.to_thread(_alembic, "upgrade", "head")
        with engine.connect() as conn:
            new = {
                name: conn.execute(
                    text("SELECT count(*) FROM authenticate_capability_token(:h)"),
                    {"h": _h(raw)},
                ).scalar_one()
                for name, raw in (("person", by_person), ("live", by_live), ("dead", by_dead))
            }
            since = dict(
                conn.execute(
                    text(
                        "SELECT id::text, authority_since > created_at FROM ai_assistants "
                        "WHERE id IN (:a, :b)"
                    ),
                    {"a": live_a, "b": dead_a},
                ).all()
            )
            flags = conn.execute(
                text(
                    "SELECT count(*) FILTER (WHERE minted_by_agent), count(*) "
                    "FROM capability_tokens WHERE org_id = :o"
                ),
                {"o": org},
            ).one()
            acl = conn.execute(
                text(
                    "SELECT p.proname, has_function_privilege('mycelium_app', p.oid, 'EXECUTE') "
                    "FROM pg_proc p WHERE p.proname IN ('capability_usable', "
                    "'agent_token_authority_since', 'member_authority_since', "
                    "'authenticate_capability_token') ORDER BY 1"
                )
            ).all()
        # No grant made before the migration survives it, not even one whose
        # authority is live: whether that authority lapsed before the
        # migration no row records, so it starts at the migration's instant
        # (third check of task 70138d5e; the backfill from created_at kept
        # "person" and "live" at 1).
        assert new == {"person": 0, "live": 0, "dead": 0}
        assert since == {str(live_a): True, str(dead_a): None}
        assert tuple(flags) == (2, 3)
        assert dict(acl) == {
            "agent_token_authority_since": False,
            "authenticate_capability_token": True,
            "capability_usable": True,
            "member_authority_since": False,
        }
    finally:
        engine.dispose()
