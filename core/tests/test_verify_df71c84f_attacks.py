"""Two takes of one task at once, against theory/Lease.sym.

Lease.sym proves ``ONE_LIVE_LEASE`` and the growth of the fences of steps
that are atomic, and the README says the task's row lock (``_lock_task``) is
what makes them so. ``test_lease_theory.py`` runs its operations one after
the other, so no test there tells the row lock from the index
``uq_task_leases_live``: with the ``FOR UPDATE`` taken out of ``_lock_task``
every test in it passes. These do not. A first take stays open until the
second one is seen waiting behind it in ``pg_stat_activity``, then commits.

Written by the independent check of task df71c84f.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Coroutine
from typing import Any

import pytest
from sqlalchemy import select, text
from test_task_lease_races import (  # type: ignore[import-not-found]
    _embedder,
    _expired_lease,
    _org,
    _task,
    _worker,
)

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import ConflictError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.task_lease import LeaseRelease, TaskLease
from mycelium_core.services import task_leases as leases_svc

__all__ = ["_embedder"]


async def _blocked_by(pid: int) -> bool:
    async with admin_session() as s:
        n = (
            await s.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid))"
                ),
                {"pid": pid},
            )
        ).scalar_one()
    return int(n) > 0


async def _rows(org: uuid.UUID, user: uuid.UUID, task_id: uuid.UUID) -> list[TaskLease]:
    async with tenant_session(str(org), str(user)) as s:
        return list(
            (
                await s.execute(
                    select(TaskLease).where(TaskLease.task_id == task_id).order_by(TaskLease.fence)
                )
            )
            .scalars()
            .all()
        )


async def _two_takes(
    org: uuid.UUID,
    user: uuid.UUID,
    task_id: uuid.UUID,
    first: uuid.UUID,
    second: uuid.UUID,
) -> tuple[TaskLease, Any]:
    """``first`` acquires in a transaction held open until ``second``'s
    acquire waits on it, then commits. Returns the first lease and what the
    second acquire returned or raised."""

    async def take_second() -> TaskLease:
        async with tenant_session(str(org), str(user)) as s:
            return await leases_svc.acquire(
                s, org_id=org, actor_id=user, task_id=task_id, worker_id=second
            )

    pending: asyncio.Task[TaskLease]
    async with tenant_session(str(org), str(user)) as s:
        a = await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task_id, worker_id=first)
        pid = int((await s.execute(text("SELECT pg_backend_pid()"))).scalar_one())
        coro: Coroutine[Any, Any, TaskLease] = take_second()
        pending = asyncio.create_task(coro)
        for _ in range(250):
            if pending.done() or await _blocked_by(pid):
                break
            await asyncio.sleep(0.02)
        else:
            pending.cancel()
            pytest.fail("the second acquire never waited on the first")
    try:
        b: Any = await pending
    except Exception as exc:
        b = exc
    return a, b


def _held_by_other(b: Any) -> bool:
    return isinstance(b, ConflictError) and b.code == MessageCode.LEASE_HELD_BY_OTHER


async def test_two_acquires_of_a_free_task_at_once_one_holds_the_other_is_told(
    _embedder: None,
) -> None:
    """Lease.sym, ``ONE_LIVE_LEASE`` under concurrency: two workers acquire a
    task nobody holds at the same instant. The second waits on the task's row
    lock, then reads the first one's lease and is told who holds it. One row,
    fence 1.

    Without the row lock the second reads no lease, inserts, and loses on the
    index with an IntegrityError: the caller is answered with a server error
    rather than with the holder, and without the index too there are two
    live rows under one fence."""
    org, user = await _org()
    task_id = await _task(org, user)
    w1, w2 = await _worker(org, user, "one"), await _worker(org, user, "two")

    a, b = await _two_takes(org, user, task_id, w1, w2)

    assert _held_by_other(b), repr(b)
    rows = await _rows(org, user, task_id)
    assert [(r.id, r.fence, r.released_at is None) for r in rows] == [(a.id, 1, True)]


async def test_two_takes_over_an_expired_lease_at_once_issue_one_new_fence(
    _embedder: None,
) -> None:
    """Lease.sym, ``ONE_LIVE_LEASE`` and the fence of ``LSTEP``: the holder's
    lease expired unswept, and two other workers take the task at once. The
    first reclaims the row and takes fence 2; the second waits on the task's
    row lock and is then told the task is held. Two rows, fences 1 and 2, the
    second unreleased.

    Without the row lock the second reads the expired row as the first left
    it, finds it released by the time its reclaim writes, counts the index
    free and inserts: an IntegrityError, or with the index gone a second live
    row carrying the same fence 2, which makes a fence no longer name one
    possession."""
    org, user = await _org()
    task_id = await _task(org, user)
    holder = await _worker(org, user, "holder")
    w1, w2 = await _worker(org, user, "one"), await _worker(org, user, "two")
    await _expired_lease(org, user, task_id, holder)

    a, b = await _two_takes(org, user, task_id, w1, w2)

    assert _held_by_other(b), repr(b)
    rows = await _rows(org, user, task_id)
    assert [r.fence for r in rows] == [1, 2]
    assert [r.released_at is None for r in rows] == [False, True]
    assert rows[1].id == a.id


async def test_a_released_and_retaken_task_never_reissues_a_fence(_embedder: None) -> None:
    """Lease.sym, the fence of ``LSTEP``: a task taken by three workers in
    turn, each possession given back by its holder or left to expire and
    swept, issues fences 1..n and never one twice, so the fence a reclaimed
    holder remembers names no later possession. The current holder renewing
    with any earlier fence is refused (``STALE_FENCE_REFUSED``)."""
    org, user = await _org()
    task_id = await _task(org, user)
    workers = [await _worker(org, user, f"w{i}") for i in range(3)]
    remembered: list[tuple[uuid.UUID, int]] = []
    for i in range(6):
        w = workers[i % 3]
        async with tenant_session(str(org), str(user)) as s:
            lease = await leases_svc.acquire(
                s, org_id=org, actor_id=user, task_id=task_id, worker_id=w
            )
            remembered.append((w, lease.fence))
            if i % 2 == 0:
                # Released by its holder.
                await leases_svc.release(
                    s,
                    org_id=org,
                    actor_id=user,
                    task_id=task_id,
                    reason=LeaseRelease.explicit,
                    worker_id=w,
                )
            else:
                # Left to expire, and swept.
                lease.expires_at = lease.acquired_at
        if i % 2 == 1:
            async with tenant_session(str(org), str(user), actor_kind="system") as s:
                await leases_svc.sweep_expired(s)
    async with tenant_session(str(org), str(user)) as s:
        current = await leases_svc.acquire(
            s, org_id=org, actor_id=user, task_id=task_id, worker_id=workers[0]
        )
    assert [f for _, f in remembered] + [current.fence] == list(range(1, 8))
    for _w, fence in remembered:
        with pytest.raises(ConflictError) as stale:
            async with tenant_session(str(org), str(user)) as s:
                await leases_svc.renew(
                    s,
                    org_id=org,
                    actor_id=user,
                    task_id=task_id,
                    worker_id=workers[0],
                    fence=fence,
                )
        assert stale.value.code == MessageCode.LEASE_FENCE_STALE
