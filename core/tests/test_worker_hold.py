"""A call holds its worker open; it does not hold the worker's other calls
(task 06283377, docs/adr/0115).

Every call that names a worker stamps it as seen and checks it open. Until
2026-12-09 both were one UPDATE in the call's transaction, so the row stayed
locked until the call ended, and a long call of a worker held every other
call of the same worker (``api/tests/test_worker_concurrent_writes``,
measured over REST on 2.6 at 455e2420). Now the check is a ``FOR SHARE``
read (``agent_workers.hold_open``), and the stamp a short transaction after
the call's has committed, on the call's own connection (``db._stamp_seen``):
on a connection of its own, as first corrected, it waited on a saturated
pool and lost the stamp exactly under load (CI run 48356406395). Asserted
here, each with two transactions overlapping on purpose, or a pool held
full:

* a close that comes during a call waits for the call to end, and the
  call's write is committed with the worker open;
* a close that commits first refuses the call that comes during it, which
  writes nothing;
* a stamp that cannot be made does not fail the call: the call goes on,
  the reading stays as it was, and the loss is logged;
* with two connections of the pool free, a call of a worker is stamped and
  takes one: a second would be granted, and counted. It was a limit of
  0.5 s on the clock until 2026-12-19, which a busy machine passed (0.85 s
  and 1.01 s in parallel runs) with no second connection;
* two calls closing their own worker at once, each holding it: one closes,
  the other is refused as a conflict (measured before the refusal: a
  ``DeadlockDetectedError``).

Mutants, each run against these tests on 2026-12-09 and reverted:

* ``hold_open`` reading without ``FOR SHARE``: the close-during-a-call test fails (the
  close does not wait, and the call commits under a closed worker);
* ``hold_open`` dropping ``closed_at IS NULL``: the call-during-a-close test fails (the
  call writes under the worker the close just closed);
* ``_stamp_seen`` letting the failure through: the stamp test fails (the
  call is refused for a reading);
* the stamp made on a connection of its own again: the pool test fails
  (the call waits for a connection the pool does not have);
* the close's UPDATE outside its savepoint, or the deadlock let through:
  the two-closes test fails (a ``DeadlockDetectedError`` reaches the caller);
* the stamp made in the call's own transaction again, as before:
  ``test_worker_concurrent_writes`` fails (the second write waits 1.5 s).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import select, text
from sqlalchemy.pool import QueuePool
from tests_helpers import peak_connections

from mycelium_core.db import STAMP_LOCK_TIMEOUT_MS, admin_session, get_engine, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ConflictError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.models.task import Task
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import signup


@pytest.fixture
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="HOLD",
        )
    return r.org_id, r.user_id


async def _worker(org: uuid.UUID, user: uuid.UUID) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        return (await workers_svc.open_worker(s, org_id=org, actor_id=user, label="w")).id


async def _close(org: uuid.UUID, user: uuid.UUID, w: uuid.UUID) -> None:
    async with tenant_session(str(org), str(user)) as s:
        await workers_svc.close_worker(s, org_id=org, actor_id=user, worker_id=w)


async def _waits_on_a_lock(fragment: str) -> bool:
    async with admin_session() as s:
        n = (
            await s.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock' AND query ILIKE :q"
                ),
                {"q": f"%{fragment}%"},
            )
        ).scalar_one()
    return int(n) > 0


async def _until_waiting(fragment: str) -> None:
    for _ in range(250):
        if await _waits_on_a_lock(fragment):
            return
        await asyncio.sleep(0.02)
    pytest.fail(f"nothing waited on a lock running {fragment!r}")


async def _row(org: uuid.UUID, user: uuid.UUID, w: uuid.UUID) -> AgentWorker:
    async with tenant_session(str(org), str(user)) as s:
        row = await s.get(AgentWorker, w)
        assert row is not None
        return row


async def test_a_close_during_a_call_waits_for_the_call(_embedder: None) -> None:
    org, user = await _org()
    w = await _worker(org, user)
    async with tenant_session(str(org), str(user), worker_id=w) as s:
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="under w")
        closing = asyncio.create_task(_close(org, user, w))
        await _until_waiting("UPDATE agent_workers")
        assert not closing.done(), "the close did not wait for the call holding the worker"
        written_while_open = (
            await s.execute(select(AgentWorker.closed_at).where(AgentWorker.id == w))
        ).scalar_one()
        assert written_while_open is None
    await closing
    async with tenant_session(str(org), str(user)) as s:
        assert await s.get(Task, task.id) is not None
    assert (await _row(org, user, w)).closed_at is not None


async def test_a_call_during_a_close_is_refused_and_writes_nothing(_embedder: None) -> None:
    org, user = await _org()
    w = await _worker(org, user)
    title = f"after the close {uuid.uuid4().hex[:6]}"

    async def call() -> None:
        async with tenant_session(str(org), str(user), worker_id=w) as s:
            await tasks_svc.create_task(s, org_id=org, actor_id=user, title=title)

    async with tenant_session(str(org), str(user)) as s:
        await workers_svc.close_worker(s, org_id=org, actor_id=user, worker_id=w)
        calling = asyncio.create_task(call())
        await _until_waiting("FOR SHARE")
        assert not calling.done()
    with pytest.raises(NotFoundError):
        await calling
    async with tenant_session(str(org), str(user)) as s:
        found = (await s.execute(select(Task.id).where(Task.title == title))).all()
    assert found == []


async def test_a_stamp_that_cannot_be_made_does_not_fail_the_call(
    _embedder: None, caplog: pytest.LogCaptureFixture
) -> None:
    """The stamp is kept from running by a table lock that lets the check
    through (``SHARE`` refuses the stamp's UPDATE and admits ``FOR SHARE``),
    held until the stamp has given up, after its lock timeout."""
    org, user = await _org()
    w = await _worker(org, user)
    seen_before = (await _row(org, user, w)).last_seen_at
    caplog.set_level(logging.WARNING, logger="mycelium.db")
    async with admin_session() as blocker:
        await blocker.execute(text("LOCK TABLE agent_workers IN SHARE MODE"))
        t0 = time.monotonic()
        async with tenant_session(str(org), str(user), worker_id=w) as s:
            task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="unstamped")
        took = time.monotonic() - t0
    assert took >= STAMP_LOCK_TIMEOUT_MS / 1000 * 0.9, took
    async with tenant_session(str(org), str(user)) as s:
        assert await s.get(Task, task.id) is not None
    assert (await _row(org, user, w)).last_seen_at == seen_before
    assert any("last_seen_at not stamped" in r.getMessage() for r in caplog.records)


async def test_a_call_of_a_worker_asks_no_second_connection(_embedder: None) -> None:
    """Every connection of this process's pool but two is held: one for the
    call, and one nobody else wants, so that a second one asked for is granted
    and counted. With a single one free it could not be: it would only wait
    and time out, the loss logged and the count still 1 (seen so on
    2026-12-19, :func:`keep_leases_alive` moved to a connection of its own:
    this test passed). That mutant now reads 2."""
    org, user = await _org()
    w = await _worker(org, user)
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(
            text("UPDATE agent_workers SET last_seen_at = now() - interval '1 hour' WHERE id = :w"),
            {"w": w},
        )
    aged = (await _row(org, user, w)).last_seen_at
    assert aged is not None
    pool = get_engine().pool
    assert isinstance(pool, QueuePool)
    free = pool.size() + pool._max_overflow - pool.checkedout()
    held = [await get_engine().connect() for _ in range(free - 2)]
    try:
        with peak_connections() as peak:
            async with tenant_session(str(org), str(user), worker_id=w) as s:
                await tasks_svc.create_task(s, org_id=org, actor_id=user, title="under load")
    finally:
        for conn in held:
            await conn.close()
    assert peak() == 1
    seen = (await _row(org, user, w)).last_seen_at
    assert seen is not None and seen > aged


async def test_two_calls_closing_their_own_worker_at_once(_embedder: None) -> None:
    """Each call holds the worker it names, and each close upgrades that hold:
    the two wait on each other, and Postgres cancels one. The cancelled one is
    refused as a conflict, not as a database error, and the other closes."""
    org, user = await _org()
    w = await _worker(org, user)
    both_hold = asyncio.Barrier(2)

    async def close_own() -> None:
        async with tenant_session(str(org), str(user), worker_id=w) as s:
            await both_hold.wait()
            await workers_svc.close_worker(s, org_id=org, actor_id=user, worker_id=w)

    out = await asyncio.gather(close_own(), close_own(), return_exceptions=True)
    refused = [o for o in out if o is not None]
    assert len(refused) == 1, out
    assert isinstance(refused[0], ConflictError), refused[0]
    assert refused[0].code == MessageCode.WORKER_CLOSE_CONCURRENT
    assert (await _row(org, user, w)).closed_at is not None
