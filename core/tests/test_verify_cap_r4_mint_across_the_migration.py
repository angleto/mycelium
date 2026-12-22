"""Non-author check r4 of task 70138d5e: a mint that straddles migration 0117.

0117 now starts every live source's authority at the migration's instant
(b3245ad9). Two interleavings the down-and-up tests do not reach:

- a grant inserted at 0116 by a transaction still open when the upgrade
  starts: the upgrade waits for it (its foreign keys hold the tables the
  upgrade alters) and the grant, committed before the backfill, must be
  refused after it;
- a mint whose transaction began before the upgrade and inserts after it
  committed: its ``created_at`` is its transaction's start, before the
  backfill, so the birth check must refuse it rather than write a grant.

Both held at b3245ad9 on the first run. Mutation observed failing: with the
backfill set back to ``created_at`` the first case authenticates (count 1)
and the second inserts without refusal.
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

from mycelium_core.db import admin_session
from mycelium_core.services.auth import signup


def _alembic(step: str, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    getattr(command, step)(
        Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), revision
    )


_INSERT = (
    "INSERT INTO capability_tokens (org_id, user_id, token_hash, prefix, action, "
    "resource_kind, resource_id, expires_at) VALUES (:o, :u, :h, 'mycelium_cap_x', "
    "'attachment:read', 'note', :r, now() + interval '1 hour')"
)


async def _person() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s, email=f"{uuid.uuid4().hex[:8]}@x.test", password="pw-strong-123", org_name="M"
        )
    return r.org_id, r.user_id


@pytest.mark.usefixtures("own_migrated_database")
async def test_a_grant_committed_while_the_upgrade_waits_is_refused_after_it() -> None:
    org, user = await _person()
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    h = hashlib.sha256(uuid.uuid4().bytes).digest()
    try:
        await asyncio.to_thread(_alembic, "downgrade", "0116")
        conn = engine.connect()
        tx = conn.begin()
        conn.execute(text(_INSERT), {"o": org, "u": user, "h": h, "r": uuid.uuid4()})
        upgrade = asyncio.create_task(asyncio.to_thread(_alembic, "upgrade", "head"))
        await asyncio.sleep(2)  # the upgrade is now queued behind the open mint
        assert not upgrade.done()
        tx.commit()
        conn.close()
        await upgrade
        with engine.connect() as c:
            accepted = c.execute(
                text("SELECT count(*) FROM authenticate_capability_token(:h)"), {"h": h}
            ).scalar_one()
        assert accepted == 0
    finally:
        engine.dispose()


@pytest.mark.usefixtures("own_migrated_database")
async def test_a_mint_begun_before_the_upgrade_and_written_after_it_is_refused() -> None:
    org, user = await _person()
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        await asyncio.to_thread(_alembic, "downgrade", "0116")
        conn = engine.connect()
        tx = conn.begin()
        conn.execute(text("SELECT now()"))  # the transaction's instant is fixed here
        await asyncio.to_thread(_alembic, "upgrade", "head")
        with pytest.raises(sa.exc.DBAPIError) as refused:
            conn.execute(
                text(_INSERT),
                {"o": org, "u": user, "h": hashlib.sha256(b"x").digest(), "r": uuid.uuid4()},
            )
        assert "capability_minted_without_live_authority" in str(refused.value)
        tx.rollback()
        conn.close()
    finally:
        engine.dispose()
