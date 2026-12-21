"""A checkpoint or a rollback leaves the session holding nothing until its
next statement, and that statement still runs as the tenant (task ed06b8ef,
round 2).

``tenant_checkpoint`` used to re-arm the tenant settings at once, which
opened the next transaction there and then: the session sat ``idle in
transaction`` with ``backend_xmin`` set through the network call the
checkpoint is there to make outside a transaction (the SdI dispatch, a
notification send). The settings are now re-armed by the first statement of
the next transaction.
"""

from __future__ import annotations

import asyncio
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_checkpoint, tenant_rollback, tenant_session
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import signup


def _backend(pid: int) -> tuple[str, object, int]:
    """``state``, ``backend_xmin`` and the number of relation locks of one
    backend, read by the owner from a connection of its own."""
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.connect() as c:
            state, xmin = c.execute(
                sa.text("SELECT state, backend_xmin FROM pg_stat_activity WHERE pid = :p"),
                {"p": pid},
            ).one()
            locks = c.execute(
                sa.text("SELECT count(*) FROM pg_locks WHERE pid = :p AND locktype = 'relation'"),
                {"p": pid},
            ).scalar_one()
            return state, xmin, locks
    finally:
        engine.dispose()


async def _workspace_with_a_task() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="CKP",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        await tasks_svc.create_task(s, org_id=r.org_id, actor_id=r.user_id, title="seen by RLS")
    return r.org_id, r.user_id


async def _visible_tasks(s: AsyncSession) -> int:
    return (await s.execute(sa.text("SELECT count(*) FROM tasks"))).scalar_one()


async def test_after_a_checkpoint_the_session_holds_nothing_and_stays_the_tenant() -> None:
    org, user = await _workspace_with_a_task()
    async with tenant_session(str(org), str(user)) as s:
        pid = (await s.execute(sa.text("SELECT pg_backend_pid()"))).scalar_one()
        before = await _visible_tasks(s)
        assert await asyncio.to_thread(_backend, pid) != ("idle", None, 0)
        await tenant_checkpoint(s)
        assert await asyncio.to_thread(_backend, pid) == ("idle", None, 0)
        # The next statement runs with the tenant's settings: RLS shows the
        # workspace's task, which a statement without them would not see.
        assert await _visible_tasks(s) == before == 1
        org_seen = (
            await s.execute(sa.text("SELECT current_setting('app.current_org', true)"))
        ).scalar_one()
        assert org_seen == str(org)


async def test_after_a_rollback_the_session_holds_nothing_and_stays_the_tenant() -> None:
    org, user = await _workspace_with_a_task()
    async with tenant_session(str(org), str(user)) as s:
        pid = (await s.execute(sa.text("SELECT pg_backend_pid()"))).scalar_one()
        await _visible_tasks(s)
        await tenant_rollback(s)
        assert await asyncio.to_thread(_backend, pid) == ("idle", None, 0)
        assert await _visible_tasks(s) == 1


async def test_a_second_checkpoint_in_a_row_re_arms_once_per_transaction() -> None:
    org, user = await _workspace_with_a_task()
    async with tenant_session(str(org), str(user)) as s:
        await _visible_tasks(s)
        await tenant_checkpoint(s)
        await _visible_tasks(s)
        await tenant_checkpoint(s)
        assert await _visible_tasks(s) == 1
