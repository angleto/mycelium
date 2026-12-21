"""0103 steps down with sessions of the hosts it added.

Seen failing on c5c2a6f9 with ``CheckViolation`` on ``ck_agent_sessions_agent``:
the downgrade put back the constraint that admits Claude Code alone over a
table holding a codex row, so a release that had recorded one could not be
rolled back.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.agent_session import SessionAgent
from mycelium_core.services import agent_sessions as sessions
from mycelium_core.services import agent_workers as workers
from mycelium_core.services.auth import signup


def _alembic(step: str, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    getattr(command, step)(
        Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), revision
    )


@pytest.mark.usefixtures("own_migrated_database")
async def test_stepping_down_drops_the_sessions_of_the_hosts_it_does_not_know() -> None:
    async with admin_session() as s:
        email = f"hosts-{uuid.uuid4().hex[:8]}@example.com"
        owner = await signup(s, email=email, password="pw-strong-123", org_name="HOSTS")
    org, user = owner.org_id, owner.user_id
    opened: dict[SessionAgent, uuid.UUID] = {}
    staffed: dict[SessionAgent, uuid.UUID] = {}
    for agent in SessionAgent:
        credential = str(uuid.uuid4())
        async with tenant_session(
            str(org), str(user), actor_kind="mcp_token", actor_subject_id=credential
        ) as s:
            row, key = await sessions.open_session(
                s, org_id=org, actor_id=user, agent=agent, host_ref=f"{agent}-1", model="m"
            )
            worker = await workers.open_worker(
                s, org_id=org, actor_id=user, label=agent.value, join_key=key
            )
            opened[agent], staffed[agent] = row.id, worker.id

    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    try:
        await asyncio.to_thread(_alembic, "downgrade", "0102")
        with engine.connect() as c:
            left = c.execute(sa.text("SELECT id, agent FROM agent_sessions")).all()
            joined = {
                r.id: r.session_id
                for r in c.execute(sa.text("SELECT id, session_id FROM agent_workers"))
            }
        claude = SessionAgent.CLAUDE_CODE
        assert [tuple(r) for r in left] == [(opened[claude], claude.value)]
        # The workers stay, with what they wrote: only their session is gone.
        assert joined == {staffed[a]: (opened[a] if a is claude else None) for a in SessionAgent}
        await asyncio.to_thread(_alembic, "upgrade", "head")
    finally:
        engine.dispose()
