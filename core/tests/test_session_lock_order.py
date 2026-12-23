"""Whatever locks several agent sessions, or the messages of several, does it
in one order, so that two of them launched together wait and never deadlock.

Observed failing on 65c3fc50 (see each test). The first row in the order is
held here, and the act under test is let run into it: taking the rows in
order, it waits with nothing in hand. The rows are rewritten last first, so
that the order the database finds them in is the opposite one.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_agent_orders import CC, _Desk, _desk  # type: ignore[import-not-found]

from mycelium_core.db import tenant_session
from mycelium_core.models.agent_session import SessionReporter
from mycelium_core.services import agent_sessions as svc

pytestmark = pytest.mark.asyncio

_LOCK = "SELECT id FROM {table} WHERE id = :i FOR NO KEY UPDATE"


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


async def _held_while_waiting(
    d: _Desk, table: str, ordered: list[uuid.UUID], act: Awaitable[Any]
) -> list[uuid.UUID]:
    """Which of ``ordered`` but the first ``act`` holds while it waits for
    the first."""
    for row in reversed(ordered):
        await d.sql(
            f"UPDATE {table} SET id = id WHERE id = :i",  # noqa: S608 (names written in this file)
            i=row,
        )
    lock = _LOCK.format(table=table)
    taken = []
    async with d.person() as first:
        await first.execute(text(lock), {"i": ordered[0]})
        pid = (await first.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        running = asyncio.ensure_future(act)
        async with asyncio.timeout(20):
            while not (
                await d.sql(
                    "SELECT count(*) FROM pg_stat_activity WHERE :p = ANY(pg_blocking_pids(pid))",
                    p=pid,
                )
            ).scalar_one():
                assert not running.done(), "the act did not wait for the first row"
                await asyncio.sleep(0.02)
        for row in ordered[1:]:
            try:
                await d.sql(f"{lock} NOWAIT", i=row)
            except DBAPIError as e:
                assert "could not obtain lock" in str(e)
                taken.append(row)
    await running
    return taken


@pytest.mark.parametrize("act", [_reconcile, _close_idle, _stop])
async def test_sessions_are_locked_lowest_id_first(
    act: Callable[[_Desk], Awaitable[Any]],
) -> None:
    """On 65c3fc50 the reconcile and the idle sweep held the other sessions
    while they waited; the stop already took them in order."""
    d = await _desk()
    sids = sorted([await d.session() for _ in range(6)])
    for sid in sids:
        await d.age("agent_sessions", "last_seen_at", sid, dt.timedelta(days=1))
    assert await _held_while_waiting(d, "agent_sessions", sids, act(d)) == []


async def test_messages_are_given_up_in_the_order_they_are_handed_out() -> None:
    """The poll that hands stops out locks them without their sessions. On
    65c3fc50 a reconcile that closed the sessions held the other messages."""
    d = await _desk()
    for sid in [await d.session() for _ in range(6)]:
        await d.age("agent_sessions", "last_seen_at", sid, dt.timedelta(days=1))
    await d.stop(d.machine)
    queued = (
        (await d.sql("SELECT id FROM agent_session_messages ORDER BY created_at, id"))
        .scalars()
        .all()
    )
    assert len(queued) == 6
    held = await _held_while_waiting(d, "agent_session_messages", list(queued), _reconcile(d))
    assert held == []
