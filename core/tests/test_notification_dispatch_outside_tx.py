"""A notification is sent with no database transaction holding a lock
(task ed06b8ef, migration 0096).

On 15 December 2026 the production worker held a transaction that had read
``tasks`` and ``notification_prefs`` idle for 136 s while an SMTP connect
timed out, and the 2.6.11 migration lost its lock race to it twice. These
tests take the locks a migration takes, from another connection, while a
send is in flight; they claim the same rows from a second dispatcher; and
they hold a send past its deadline and a pass past its budget.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Callable

import pytest
import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.notification import (
    Notification,
    NotificationChannelKind,
    NotificationStatus,
)
from mycelium_core.services import notifications as nf
from mycelium_core.services.auth import signup

# The tables the reminder sweep reads before it dispatches, and the one the
# dispatcher writes: a migration that alters any of them needs ACCESS
# EXCLUSIVE, which waits behind any lock a transaction keeps on them.
_TABLES = "notifications, notification_prefs, tasks, push_subscriptions"


def _try_exclusive_locks() -> str:
    """Take ACCESS EXCLUSIVE on ``_TABLES`` as the owner, from a connection
    of its own, and give it back. Returns ``"free"`` or the error."""
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.connect() as c:
            c.execute(sa.text("SET lock_timeout = '2s'"))
            try:
                c.execute(sa.text(f"LOCK TABLE {_TABLES} IN ACCESS EXCLUSIVE MODE"))
            except OperationalError as exc:
                return type(exc.orig).__name__
            finally:
                c.rollback()
        return "free"
    finally:
        engine.dispose()


class _Sender:
    """Runs ``during`` inside every send, then records it."""

    def __init__(self, during: Callable[[], object] | None = None) -> None:
        self.during = during
        self.sent: list[str] = []
        self.seen: list[object] = []

    async def send(
        self, *, channel: NotificationChannelKind, target: str, title: str, body: str
    ) -> None:
        if self.during is not None:
            result = self.during()
            if asyncio.iscoroutine(result):
                result = await result
            self.seen.append(result)
        self.sent.append(title)


class _SlowSender:
    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.started: list[str] = []

    async def send(
        self, *, channel: NotificationChannelKind, target: str, title: str, body: str
    ) -> None:
        self.started.append(title)
        await asyncio.sleep(self.seconds)


async def _workspace_with_pending(titles: list[str]) -> tuple[uuid.UUID, uuid.UUID]:
    """A workspace whose owner has the email channel on and one pending
    email notification per title, committed."""
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    async with admin_session() as s:
        r = await signup(s, email=email, password="pw-strong-123", org_name="NTX")
    org, user = r.org_id, r.user_id
    async with tenant_session(str(org), str(user)) as s:
        await nf.set_pref(
            s, org_id=org, actor_id=user, channel=NotificationChannelKind.email, enabled=True
        )
        for title in titles:
            await nf.enqueue(
                s,
                org_id=org,
                actor_id=user,
                user_id=user,
                channel=NotificationChannelKind.email,
                kind="test",
                title=title,
                body="b",
                dedupe_key=f"ntx:{title}",
            )
    return org, user


async def _rows(org: uuid.UUID, user: uuid.UUID) -> dict[str, Notification]:
    async with tenant_session(str(org), str(user)) as s:
        rows = (
            (await s.execute(select(Notification).where(Notification.org_id == org)))
            .scalars()
            .all()
        )
        return {n.title: n for n in rows}


def _backend(pid: int) -> tuple[str, object]:
    """``state`` and ``backend_xmin`` of one backend, read by the owner."""
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.connect() as c:
            row = c.execute(
                sa.text("SELECT state, backend_xmin FROM pg_stat_activity WHERE pid = :p"),
                {"p": pid},
            ).one()
            return row[0], row[1]
    finally:
        engine.dispose()


async def test_a_send_runs_while_a_migration_could_take_every_lock() -> None:
    org, user = await _workspace_with_pending(["one"])
    async with tenant_session(str(org), str(user)) as s:
        pid = (await s.execute(sa.text("SELECT pg_backend_pid()"))).scalar_one()

        async def _during() -> tuple[str, tuple[str, object]]:
            locks = await asyncio.to_thread(_try_exclusive_locks)
            return locks, await asyncio.to_thread(_backend, pid)

        snd = _Sender(during=_during)
        # The sweep's own read of tasks before it dispatches, as the
        # reminder loop does in the same transaction.
        await s.execute(sa.text("SELECT count(*) FROM tasks"))
        r = await nf.dispatch_pending(s, org_id=org, actor_id=user, sender=snd)
    # No lock a migration would wait on, and no transaction at all: an idle
    # transaction would hold a pool connection and the vacuum horizon
    # through the send (round 2).
    assert snd.seen == [("free", ("idle", None))]
    assert (r.sent, r.failed) == (1, 0)


async def test_the_lock_probe_sees_a_lock_held_by_an_open_read() -> None:
    """The probe of the test above, on a transaction known to hold a lock:
    without this an always-"free" probe would pass it."""
    org, user = await _workspace_with_pending([])
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(sa.text("SELECT count(*) FROM tasks"))
        seen = await asyncio.to_thread(_try_exclusive_locks)
    assert seen == "LockNotAvailable"


async def test_a_row_in_flight_is_not_sent_by_a_second_dispatcher() -> None:
    org, user = await _workspace_with_pending(["one"])
    second = _Sender()

    async def _second_pass() -> nf.DispatchResult:
        async with tenant_session(str(org), str(user)) as s2:
            return await nf.dispatch_pending(s2, org_id=org, actor_id=user, sender=second)

    first = _Sender(during=_second_pass)
    async with tenant_session(str(org), str(user)) as s:
        r = await nf.dispatch_pending(s, org_id=org, actor_id=user, sender=first)
    assert first.sent == ["one"]
    assert second.sent == []
    inner = first.seen[0]
    assert isinstance(inner, nf.DispatchResult)
    assert (inner.sent, inner.failed) == (0, 0)
    assert (r.sent, r.failed) == (1, 0)
    row = (await _rows(org, user))["one"]
    assert row.status is NotificationStatus.sent
    assert row.claimed_at is None


async def test_a_claim_is_due_again_only_once_its_lease_has_run_out() -> None:
    org, user = await _workspace_with_pending(["fresh", "stale"])
    now = dt.datetime.now(tz=dt.UTC)
    async with tenant_session(str(org), str(user)) as s:
        for title, at in (
            ("fresh", now - dt.timedelta(seconds=5)),
            ("stale", now - nf.CLAIM_LEASE - dt.timedelta(seconds=5)),
        ):
            moved = await s.execute(
                sa.text(
                    "UPDATE notifications SET claimed_at = :at WHERE org_id = :o AND title = :t"
                ),
                {"at": at, "o": org, "t": title},
            )
            assert moved.rowcount == 1
    snd = _Sender()
    async with tenant_session(str(org), str(user)) as s:
        r = await nf.dispatch_pending(s, org_id=org, actor_id=user, sender=snd)
    assert snd.sent == ["stale"]
    assert (r.sent, r.failed) == (1, 0)
    rows = await _rows(org, user)
    assert rows["fresh"].status is NotificationStatus.pending
    assert rows["fresh"].claimed_at is not None


async def test_a_send_past_its_deadline_is_recorded_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(nf, "SEND_DEADLINE", dt.timedelta(seconds=0.2))
    org, user = await _workspace_with_pending(["slow"])
    async with tenant_session(str(org), str(user)) as s:
        r = await nf.dispatch_pending(s, org_id=org, actor_id=user, sender=_SlowSender(5))
    assert (r.sent, r.failed) == (0, 1)
    row = (await _rows(org, user))["slow"]
    assert row.status is NotificationStatus.failed
    assert row.last_error is not None and row.last_error.startswith("send timed out")
    assert row.attempts == 1
    assert row.claimed_at is None


async def test_a_row_the_budget_does_not_reach_is_released_unsent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(nf, "DISPATCH_BUDGET", dt.timedelta(seconds=0.3))
    org, user = await _workspace_with_pending(["a", "b"])
    snd = _SlowSender(1)
    async with tenant_session(str(org), str(user)) as s:
        r = await nf.dispatch_pending(s, org_id=org, actor_id=user, sender=snd)
    # The first send is cut at what is left of the budget; the other never
    # starts and goes back to the queue as it was. Both rows were enqueued
    # in one transaction, so which goes first is the id's order.
    assert len(snd.started) == 1
    tried = snd.started[0]
    left = ({"a", "b"} - {tried}).pop()
    assert (r.sent, r.failed) == (0, 1)
    rows = await _rows(org, user)
    assert rows[tried].status is NotificationStatus.failed
    assert rows[left].status is NotificationStatus.pending
    assert rows[left].claimed_at is None
    assert rows[left].attempts == 0
