"""Whatever locks several agent sessions, or the messages of several, does it
in one order, so that two of them launched together wait and never deadlock.

Every row the act under test may lock is held here, each by a transaction of
its own, and let go one at a time as the act comes to it: what it waits for,
in turn, is the order it takes them in, all of it. Holding only the first row
and looking at the others did not settle it. An idle sweep that locks rows as
the database finds them goes through a hash of random ids, so the lowest came
first by chance and the defect passed, 2 times in 20 with 6 sessions, however
the rows were rewritten. Seven rows come in order by chance 1 time in 5,040.
Each test says the revision it was observed failing on.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from test_agent_orders import CC, _Desk, _desk  # type: ignore[import-not-found]

from mycelium_core.db import tenant_session
from mycelium_core.models.agent_session import SessionReporter
from mycelium_core.services import agent_sessions as svc

pytestmark = pytest.mark.asyncio

_Row = tuple[str, uuid.UUID]
_NEW_MUTE = "a mute not written yet"
_LOCK = {
    "agent_sessions": "SELECT 1 FROM agent_sessions WHERE id = :i FOR NO KEY UPDATE",
    "agent_session_messages": (
        "SELECT 1 FROM agent_session_messages WHERE id = :i FOR NO KEY UPDATE"
    ),
    "agent_session_seen": (
        "SELECT 1 FROM agent_session_seen WHERE session_id = :i FOR NO KEY UPDATE"
    ),
    "agent_session_mutes": (
        "SELECT 1 FROM agent_session_mutes WHERE session_id = :i FOR NO KEY UPDATE"
    ),
}
_LOCK[_NEW_MUTE] = (
    "INSERT INTO agent_session_mutes (session_id, user_id, org_id, muted_at) "
    "SELECT id, opened_by_user_id, org_id, now() FROM agent_sessions WHERE id = :i RETURNING 1"
)
_SEVERAL = 7


async def _reconcile(d: _Desk) -> Any:
    async with d.host() as s:
        return await svc.reconcile(
            s,
            **d.who,
            agent=CC,
            machine="lab",
            alive=[],
            reported_by=SessionReporter.ORCHESTRATOR,
        )


async def _close_idle(d: _Desk) -> Any:
    async with tenant_session(str(d.org), str(d.user), actor_kind="system") as s:
        return await svc.close_idle(s, idle_for=dt.timedelta(hours=1))


async def _stop(d: _Desk) -> Any:
    return await d.stop(d.machine)


async def _taken(d: _Desk, rows: list[_Row], act: Awaitable[Any]) -> list[_Row]:
    """The order in which ``act`` locks the ``rows``, one of each only."""
    order: list[_Row] = []
    async with AsyncExitStack() as stack:
        holders: dict[int, tuple[_Row, AsyncSession]] = {}
        for table, i in rows:
            holder = await stack.enter_async_context(d.person())
            assert (await holder.execute(text(_LOCK[table]), {"i": i})).one(), "no such row"
            pid = (await holder.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            holders[pid] = ((table, i), holder)
        running = asyncio.ensure_future(act)
        # Only a failing run spends it: 20 s ran out once at a load of 165.
        async with asyncio.timeout(60):
            while holders:
                assert not running.done(), f"the act ended without locking {holders.values()}"
                waited = (
                    await d.sql(
                        "SELECT h FROM unnest(CAST(:p AS int[])) AS h WHERE EXISTS ("
                        "SELECT 1 FROM pg_stat_activity WHERE h = ANY(pg_blocking_pids(pid)))",
                        p=list(holders),
                    )
                ).scalars()
                for pid in waited:
                    row, holder = holders.pop(pid)
                    order.append(row)
                    await holder.rollback()
                await asyncio.sleep(0.02)
            await running
    return order


@pytest.mark.parametrize("act", [_reconcile, _close_idle, _stop])
async def test_sessions_are_locked_lowest_id_first(
    act: Callable[[_Desk], Awaitable[Any]],
) -> None:
    """On 65c3fc50 the reconcile and the idle sweep took them as the database
    found them; the stop already took them in order."""
    d = await _desk()
    sids = [await d.session() for _ in range(_SEVERAL)]
    for sid in sids:
        await d.age("agent_sessions", "last_seen_at", sid, dt.timedelta(days=1))
    rows = [("agent_sessions", i) for i in sids]
    assert await _taken(d, rows, act(d)) == sorted(rows)


async def test_messages_are_given_up_in_the_order_they_are_handed_out() -> None:
    """The poll that hands stops out locks them without their sessions, oldest
    first. On 65c3fc50 a reconcile that closed the sessions took them as the
    database found them."""
    d = await _desk()
    for sid in [await d.session() for _ in range(_SEVERAL)]:
        await d.age("agent_sessions", "last_seen_at", sid, dt.timedelta(days=1))
    await d.stop(d.machine)
    queued = await d.sql("SELECT id FROM agent_session_messages ORDER BY created_at, id")
    rows = [("agent_session_messages", i) for i in queued.scalars()]
    assert len(rows) == _SEVERAL
    assert await _taken(d, rows, _reconcile(d)) == rows


async def test_a_session_is_locked_before_its_seen_mark() -> None:
    """A close locks the session, then deletes the mark. On f6707d65 the
    person's second look took the mark first."""
    d = await _desk()
    sid = await d.session()

    async def seen() -> None:
        async with d.person() as s:
            await svc.mark_seen(s, **d.who, session_id=sid)

    await seen()
    rows = [("agent_sessions", sid), ("agent_session_seen", sid)]
    assert await _taken(d, rows, seen()) == rows


async def test_a_session_is_locked_before_its_mute() -> None:
    """A close locks the session, then deletes the mute. On f6707d65 the
    person's choice was written without the session being locked."""
    d = await _desk()
    sid = await d.session()

    async def mute(muted: bool) -> None:
        async with d.person() as s:
            await svc.set_muted(s, **d.who, session_id=sid, muted=muted)

    await mute(True)
    rows = [("agent_sessions", sid), ("agent_session_mutes", sid)]
    assert await _taken(d, rows, mute(False)) == rows


async def test_a_session_is_locked_before_it_is_muted() -> None:
    """A mute written while the session closed stayed on the closed session,
    6 times in 6 with the lock kept only where a mute is lifted, and the test
    of lifting it passed. There is no row to hold yet, so the same mute is
    held half written: the insert waits for it, and in its turn."""
    d = await _desk()
    sid = await d.session()

    async def mute() -> None:
        async with d.person() as s:
            await svc.set_muted(s, **d.who, session_id=sid, muted=True)

    rows = [("agent_sessions", sid), (_NEW_MUTE, sid)]
    assert await _taken(d, rows, mute()) == rows
