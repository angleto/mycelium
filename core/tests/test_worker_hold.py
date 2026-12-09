"""A call holds its worker open; it does not hold the worker's other calls
(task 06283377, docs/adr/0115).

Every call that names a worker stamps it as seen and checks it open. Until
2026-12-09 both were one UPDATE in the call's transaction, so the row stayed
locked until the call ended, and a long call of a worker held every other
call of the same worker (``api/tests/test_worker_concurrent_writes``,
measured over REST on 2.6 at 455e2420). Now the stamp is a short transaction
of its own and the check a ``FOR SHARE`` read (``agent_workers.touch``).
Asserted here, each with two transactions overlapping on purpose:

* a close that comes during a call waits for the call to end, and the
  call's write is committed with the worker open;
* a close that commits first refuses the call that comes during it, which
  writes nothing;
* a stamp that cannot be made does not fail the call: the call goes on,
  the reading stays as it was, and the loss is logged;
* two calls closing their own worker at once, each holding it: one closes,
  the other is refused as a conflict (measured before the refusal: a
  ``DeadlockDetectedError``).

Mutants, each run against these tests on 2026-12-09 and reverted:

* ``hold_open`` reading without ``FOR SHARE``: the first test fails (the
  close does not wait, and the call commits under a closed worker);
* ``hold_open`` dropping ``closed_at IS NULL``: the second test fails (the
  call writes under the worker the close just closed);
* ``_stamp_seen`` letting the failure through: the third test fails (the
  call is refused for a reading);
* the close's UPDATE outside its savepoint, or the deadlock let through:
  the fourth test fails (a ``DeadlockDetectedError`` reaches the caller);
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

from mycelium_core.db import admin_session, tenant_session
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
    held until the stamp has given up."""
    org, user = await _org()
    w = await _worker(org, user)
    seen_before = (await _row(org, user, w)).last_seen_at
    caplog.set_level(logging.WARNING, logger="mycelium.agent_workers")
    async with admin_session() as blocker:
        await blocker.execute(text("LOCK TABLE agent_workers IN SHARE MODE"))
        t0 = time.monotonic()
        async with tenant_session(str(org), str(user), worker_id=w) as s:
            task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="unstamped")
        took = time.monotonic() - t0
    assert took >= workers_svc.STAMP_TIMEOUT_SECONDS * 0.9, took
    async with tenant_session(str(org), str(user)) as s:
        assert await s.get(Task, task.id) is not None
    assert (await _row(org, user, w)).last_seen_at == seen_before
    assert any("last_seen_at not stamped" in r.getMessage() for r in caplog.records)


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
