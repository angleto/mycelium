"""Whatever locks several agent sessions, or the messages of several, does it
in one order, so that two of them launched together wait and never deadlock.

Each test says the revision it was observed failing on. The first row in the
order is held here, and the act under test is let run into it: taking the
rows in order, it waits with nothing in hand. The rows are rewritten last
first, so that the order the database finds them in is the opposite one.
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
    d: _Desk, first: tuple[str, dict[str, Any]], others: list[tuple[str, dict[str, Any]]], act: Any
) -> list[dict[str, Any]]:
    """Which of the ``others`` ``act`` holds while it waits for ``first``,
    each a statement that locks one row and its values."""
    taken = []
    async with d.person() as holder:
        await holder.execute(text(first[0]), first[1])
        pid = (await holder.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        running = asyncio.ensure_future(act)
        # Only a failing run spends it: 20 s ran out once at a load of 165.
        async with asyncio.timeout(60):
            while not (
                await d.sql(
                    "SELECT count(*) FROM pg_stat_activity WHERE :p = ANY(pg_blocking_pids(pid))",
                    p=pid,
                )
            ).scalar_one():
                assert not running.done(), "the act did not wait for the first row"
                await asyncio.sleep(0.02)
        for lock, values in others:
            try:
                found = (await d.sql(f"{lock} NOWAIT", **values)).all()
                assert len(found) == 1, "the row to look at is not there"
            except DBAPIError as e:
                assert "could not obtain lock" in str(e)
                taken.append(values)
    await running
    return taken


def _rows(table: str, ids: list[uuid.UUID]) -> list[tuple[str, dict[str, Any]]]:
    return [(_LOCK.format(table=table), {"i": i}) for i in ids]


@pytest.mark.parametrize("act", [_reconcile, _close_idle, _stop])
async def test_sessions_are_locked_lowest_id_first(
    act: Callable[[_Desk], Awaitable[Any]],
) -> None:
    """On 65c3fc50 the reconcile and the idle sweep held the other sessions
    while they waited; the stop already took them in order. Every index a
    plan may read them by runs against their ids: with random values the
    lowest came first by chance, 5 times in 24."""
    d = await _desk()
    sids = sorted([await d.session() for _ in range(6)])
    for n, sid in enumerate(reversed(sids)):
        await d.sql(
            "UPDATE agent_sessions SET host_ref = :r, "
            "last_seen_at = now() - interval '1 day' + :n * interval '1 minute' WHERE id = :i",
            r=f"ref-{n}",
            n=n,
            i=sid,
        )
    first, *others = _rows("agent_sessions", sids)
    assert await _held_while_waiting(d, first, others, act(d)) == []


async def test_messages_are_given_up_in_the_order_they_are_handed_out() -> None:
    """The poll that hands stops out locks them without their sessions. On
    65c3fc50 a reconcile that closed the sessions held the other messages.
    The stops of one act share their time, so their order was that of their
    ids and the index read them by session: the first came first by chance,
    once in 6. Here each is older the higher the id of its session."""
    d = await _desk()
    for sid in [await d.session() for _ in range(6)]:
        await d.age("agent_sessions", "last_seen_at", sid, dt.timedelta(days=1))
    await d.stop(d.machine)
    by_session = (
        (await d.sql("SELECT id FROM agent_session_messages ORDER BY session_id")).scalars().all()
    )
    assert len(by_session) == 6
    for n, mid in enumerate(by_session):
        await d.sql(
            "UPDATE agent_session_messages "
            "SET created_at = created_at - :n * interval '1 second' WHERE id = :i",
            n=n,
            i=mid,
        )
    queued = list(reversed(by_session))
    first, *others = _rows("agent_session_messages", queued)
    assert await _held_while_waiting(d, first, others, _reconcile(d)) == []


async def test_a_session_is_locked_before_its_seen_mark() -> None:
    """A close locks the session, then deletes the mark. On f6707d65 the
    person's second look held the mark while it waited for the session."""
    d = await _desk()
    sid = await d.session()

    async def seen() -> None:
        async with d.person() as s:
            await svc.mark_seen(s, **d.who, session_id=sid)

    await seen()
    mark = (
        "SELECT session_id FROM agent_session_seen WHERE session_id = :i FOR NO KEY UPDATE",
        {"i": sid},
    )
    (session,) = _rows("agent_sessions", [sid])
    assert await _held_while_waiting(d, session, [mark], seen()) == []
