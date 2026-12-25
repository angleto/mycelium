"""The lease against theory/Lease.sym, one test per theorem of its first model.

Lease.sym proves, of the lease rows of one task, that every operation keeps
one unreleased row at most and fences growing with the rows
(``LSTEP_KEEPS``, ``ONE_LIVE_LEASE``), that a renewal with an earlier
possession's fence is refused (``STALE_FENCE_REFUSED``), that a pull does not
receive a task another pull holds (``PULLS_DIFFER``,
``CONCURRENT_PULLS_BREAK``), that a deadline is the time granted counted
from the start the row records (``TAKE_TTL``, ``PULL_TTL``, ``RENEW_TTL``,
``D1_BREAKS``), and that a model's take, pull, renewal and acquire again
record a deadline within the budget (``TAKE_WITHIN_BUDGET``,
``PULL_WITHIN_BUDGET``, ``RENEW_WITHIN_BUDGET``, ``EXTEND_WITHIN_BUDGET``).
These tests run the operations of ``services/task_leases.py`` against the
database and read the rows back.

Its steps are atomic by assumption, which the task's row lock discharges:
the tests that run two takes at once are the ones that tell the lock from
the index ``uq_task_leases_live``, here and in
``test_verify_df71c84f_attacks.py``.

Its second and third models (resource scopes, lock order) are contracts for
code not yet written (tasks c2404273 and d997654d) and have no test here.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import random
import types
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from test_escalation import _budget_seconds, _state  # type: ignore[import-not-found]
from test_task_close_check import as_owner  # type: ignore[import-not-found]
from test_verification_record import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _embedder,
    _Org,
    _org,
)
from tests_helpers import leave_handoff

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import ConflictError, DomainError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.task_lease import LeaseRelease, TaskLease
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import escalations as esc_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc

__all__ = ["_embedder"]


async def _rows(o: _Org, task_id: uuid.UUID) -> list[TaskLease]:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return list(
            (
                await s.execute(
                    select(TaskLease).where(TaskLease.task_id == task_id).order_by(TaskLease.fence)
                )
            )
            .scalars()
            .all()
        )


def _assert_invariant(rows: list[TaskLease]) -> None:
    """LINV of Lease.sym, read from the table: at most one unreleased row,
    and it is the last one inserted; the fences grow with the rows. A fence
    is one past the highest the task ever issued, so the fences of n rows are
    exactly 1..n, and the unreleased row carries n."""
    fences = [r.fence for r in rows]
    assert fences == list(range(1, len(rows) + 1)), fences
    unreleased = [r for r in rows if r.released_at is None]
    assert len(unreleased) <= 1, [(r.fence, r.holder_worker_id) for r in unreleased]
    if unreleased:
        assert unreleased[0].fence == len(rows)


async def _state_id(o: _Org, task_id: uuid.UUID) -> uuid.UUID:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return (await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)).state_id


def _seconds(a: dt.datetime, b: dt.datetime) -> float:
    return (a - b).total_seconds()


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


async def _second_while_first_open(
    o: _Org,
    first: Callable[[AsyncSession], Awaitable[Any]],
    second: Callable[[], Awaitable[Any]],
) -> tuple[Any, Any]:
    """Run ``first`` in a transaction held open until ``second``, started
    meanwhile in a session of its own, waits on it or has ended; then commit
    it. Returns what ``first`` returned and what ``second`` returned or
    raised. Two steps of Lease.sym at once, which only the task's row lock
    makes one after the other."""
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        a = await first(s)
        pid = int((await s.execute(text("SELECT pg_backend_pid()"))).scalar_one())
        pending = asyncio.ensure_future(second())
        for _ in range(250):
            if pending.done() or await _blocked_by(pid):
                break
            await asyncio.sleep(0.02)
        else:
            pending.cancel()
            pytest.fail("the second operation neither waited on the first nor ended")
    try:
        b: Any = await pending
    except Exception as exc:
        b = exc
    return a, b


async def _spent_before(o: _Org, task_id: uuid.UUID, w: uuid.UUID, seconds: float) -> None:
    """A possession of ``task_id`` by ``w`` that held it exactly ``seconds``
    and was given back: the end is the release's, the start is planted that
    far before it. Planted before the release, the start was ``seconds``
    before the planting's clock, and the milliseconds to the release were
    spent as well, which the spend rounded up counts as one more second."""
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        lease = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w
        )
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await leave_handoff(s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w)
        await leases_svc.release(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=LeaseRelease.explicit,
            worker_id=w,
        )
    as_owner(
        TaskLease.__table__.update()
        .where(TaskLease.id == lease.id)
        .values(acquired_at=TaskLease.__table__.c.released_at - dt.timedelta(seconds=seconds))
    )


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_any_sequence_of_lease_operations_keeps_one_unreleased_row(
    seed: int, _embedder: None
) -> None:
    """Lease.sym, ``LSTEP_KEEPS`` and ``ONE_LIVE_LEASE``: from a task with no
    lease, a seeded sequence of takes (acquire, pull, the owner preempting),
    renewals with the current fence or an old one, releases, expiries and
    sweeps, workers closing, and moves of the task, leaves after every step
    at most one unreleased row, the last one inserted, with fences 1..n. A
    refused operation changes nothing; an insert the index refused would
    fail the test as an IntegrityError, so the steps reach it on their own.
    The steps run one after the other: that they are atomic is the
    assumption the row lock discharges, and the tests that run two at once
    check it.

    Observed failing on 2026-12-09 with ``_reclaim_expired`` returning True
    without ending the row: pull and acquire inserted over an expired
    unreleased row and the index refused the insert."""
    rnd = random.Random(seed)  # noqa: S311 -- a seeded sequence of operations, not a secret
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    workers = [await o.worker(f"w{i}") for i in range(3)]
    fences: dict[uuid.UUID, int] = {}

    # Every take over an expired row that nobody swept, first, then any
    # sequence: a random one meets that case too rarely to be relied on.
    prefix = [
        ("acquire", 0),
        ("expire", 0),
        ("pull", 1),
        ("expire", 1),
        ("acquire", 2),
        ("expire", 2),
        ("preempt", 0),
        # A worker closing while it holds the task: release_all_for_worker.
        ("expire", 0),
        ("acquire", 1),
        ("close", 1),
    ]
    ops = ["acquire", "pull", "preempt", "renew", "release", "expire", "move", "close"]
    weights = [3, 3, 1, 2, 2, 3, 1, 1]
    for step in range(len(prefix) + 40):
        if step < len(prefix):
            op, n = prefix[step]
            w = workers[n]
            sweep = False
        else:
            op = rnd.choices(ops, weights)[0]
            w = rnd.choice(workers)
            sweep = rnd.random() < 0.5
        try:
            if op == "acquire":
                async with o.session(AGENT) as s:  # type: ignore[attr-defined]
                    lease = await leases_svc.acquire(
                        s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w
                    )
                fences[w] = lease.fence
            elif op == "pull":
                state_id = await _state_id(o, task_id)
                async with o.session(AGENT) as s:  # type: ignore[attr-defined]
                    _, lease = await leases_svc.pull(
                        s,
                        org_id=o.org,
                        actor_id=o.user,
                        state_id=state_id,
                        worker_id=w,
                        exclude_own_handoffs=False,
                    )
                fences[w] = lease.fence
            elif op == "preempt":
                async with o.session(PERSON) as s:  # type: ignore[attr-defined]
                    await leases_svc.acquire(
                        s, org_id=o.org, actor_id=o.user, task_id=task_id, preempt=True
                    )
            elif op == "renew":
                async with o.session(AGENT) as s:  # type: ignore[attr-defined]
                    await leases_svc.renew(
                        s,
                        org_id=o.org,
                        actor_id=o.user,
                        task_id=task_id,
                        worker_id=w,
                        fence=fences.get(w, 1),
                    )
            elif op == "release":
                async with o.session(AGENT) as s:  # type: ignore[attr-defined]
                    await leases_svc.release(
                        s,
                        org_id=o.org,
                        actor_id=o.user,
                        task_id=task_id,
                        reason=LeaseRelease.explicit,
                        worker_id=w,
                    )
            elif op == "expire":
                # The passing of time, planted: the deadline moves into the
                # past, and the sweep finds it or nobody does.
                as_owner(
                    TaskLease.__table__.update()
                    .where(TaskLease.task_id == task_id, TaskLease.released_at.is_(None))
                    .values(expires_at=sa.func.now() - dt.timedelta(seconds=1))
                )
                if sweep:
                    async with tenant_session(str(o.org), str(o.user), actor_kind="system") as s:
                        await leases_svc.sweep_expired(s)
            elif op == "close":
                held = [
                    r
                    for r in await _rows(o, task_id)
                    if r.released_at is None and r.holder_worker_id == w
                ]
                assert held or step >= len(prefix), "the prefix closes a worker holding the task"
                async with o.session(AGENT) as s:  # type: ignore[attr-defined]
                    await workers_svc.close_worker(s, org_id=o.org, actor_id=o.user, worker_id=w)
                assert not [
                    r
                    for r in await _rows(o, task_id)
                    if r.released_at is None and r.holder_worker_id == w
                ]
                # A closed worker takes nothing again: a fresh one stands in.
                workers[workers.index(w)] = await o.worker(f"w{step}")
            else:
                here = await _state_id(o, task_id)
                there = "checking" if here == o.states["working"] else "working"
                await o.move(PERSON, task_id, there)
        except (DomainError, NotFoundError):
            pass
        _assert_invariant(await _rows(o, task_id))


async def test_a_renewal_with_an_earlier_possessions_fence_is_refused(_embedder: None) -> None:
    """Lease.sym, ``STALE_FENCE_REFUSED``: a worker that held the task under
    fence 1, gave it back and took it again under fence 2 is refused a
    renewal presenting fence 1, and granted one presenting 2.

    Observed failing on 2026-12-09 with the fence comparison removed from
    ``renew``: the renewal with fence 1 extended the lease."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    w = await o.worker("holder")
    for _ in range(2):
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            first = await leases_svc.acquire(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w
            )
        if first.fence == 1:
            async with o.session(AGENT) as s:  # type: ignore[attr-defined]
                await leave_handoff(s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w)
                await leases_svc.release(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    task_id=task_id,
                    reason=LeaseRelease.explicit,
                    worker_id=w,
                )
    assert first.fence == 2
    with pytest.raises(ConflictError) as stale:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await leases_svc.renew(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, fence=1
            )
    assert stale.value.code == MessageCode.LEASE_FENCE_STALE
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        renewed = await leases_svc.renew(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, fence=2
        )
    assert renewed.id == first.id
    _assert_invariant(await _rows(o, task_id))


async def test_two_pulls_at_once_do_not_receive_the_same_task(_embedder: None) -> None:
    """Lease.sym, ``PULLS_DIFFER`` and ``CONCURRENT_PULLS_BREAK``: with one
    task in the station, a second pull started while the first one's
    transaction is still open steps over the locked row and finds the queue
    empty, and so does a pull after the first committed, while its
    possession runs. One lease, the first puller's.

    ``CONCURRENT_PULLS_BREAK`` is what two pulls reading the same rows would
    do: both find the task unheld, both insert. The pull's ``FOR UPDATE ...
    SKIP LOCKED`` is what makes the second read what the first wrote. The
    pull refuses a held task three times over after that: ``takeable._held`` among
    its candidates, the skip of a live row it finds, and the deadline
    re-read in ``_reclaim_expired``. Observed failing on 2026-12-09 with all
    three removed: the pull after the commit ended the first possession and
    took the task. With the first removed, or the first two, it passed.
    Observed failing on 2026-12-12 with ``FOR UPDATE ... SKIP LOCKED``
    taken out of the pull's choice: the second pull, run while the first
    is open, did not find the queue empty."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    first, second = await o.worker("first"), await o.worker("second")
    state_id = o.states["working"]

    async def pull(w: uuid.UUID) -> object:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            try:
                return await leases_svc.pull(
                    s, org_id=o.org, actor_id=o.user, state_id=state_id, worker_id=w
                )
            except NotFoundError as exc:
                return exc

    async def pull_first(s: AsyncSession) -> Any:
        return await leases_svc.pull(
            s, org_id=o.org, actor_id=o.user, state_id=state_id, worker_id=first
        )

    (got, lease), meanwhile = await _second_while_first_open(o, pull_first, lambda: pull(second))
    after = await pull(second)

    assert got.id == task_id
    for refused in (meanwhile, after):
        assert isinstance(refused, NotFoundError), refused
        assert refused.code == MessageCode.LEASE_QUEUE_EMPTY
    rows = await _rows(o, task_id)
    assert [(r.id, r.holder_worker_id) for r in rows] == [(lease.id, first)]


@pytest.mark.parametrize("first_op", ["pull", "acquire"])
async def test_a_pull_and_an_acquire_of_one_task_at_once_one_holds(
    first_op: str, _embedder: None
) -> None:
    """Lease.sym, ``LSTEP_KEEPS`` and ``ONE_LIVE_LEASE`` with two steps at
    once, a pull and an acquire of one task: the second step starts while
    the first one's transaction is open. Behind a pull, the acquire waits on
    the task's row lock and is then told who holds the task; behind an
    acquire, the pull steps over the locked row and finds the queue empty.
    One row, fence 1, the first one's.

    The model's steps are atomic by assumption, and these are the steps the
    assumption is about: the task's row lock (``_lock_task``, and the pull's
    ``FOR UPDATE ... SKIP LOCKED``) discharges it. Observed failing on
    2026-12-12: the pull first, with the ``FOR UPDATE`` taken out of
    ``_lock_task``; the acquire first, with ``FOR UPDATE ... SKIP LOCKED``
    taken out of the pull's choice."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    one, two = await o.worker("one"), await o.worker("two")
    state_id = o.states["working"]

    async def pull(s: AsyncSession, w: uuid.UUID) -> TaskLease:
        return (
            await leases_svc.pull(s, org_id=o.org, actor_id=o.user, state_id=state_id, worker_id=w)
        )[1]

    async def acquire(s: AsyncSession, w: uuid.UUID) -> TaskLease:
        return await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w
        )

    take_first, take_second = (pull, acquire) if first_op == "pull" else (acquire, pull)

    async def second() -> TaskLease:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            return await take_second(s, two)

    a, b = await _second_while_first_open(o, lambda s: take_first(s, one), second)

    if first_op == "pull":
        assert isinstance(b, ConflictError), repr(b)
        assert b.code == MessageCode.LEASE_HELD_BY_OTHER
    else:
        assert isinstance(b, NotFoundError), repr(b)
        assert b.code == MessageCode.LEASE_QUEUE_EMPTY
    rows = await _rows(o, task_id)
    assert [(r.id, r.fence, r.released_at is None) for r in rows] == [(a.id, 1, True)]
    _assert_invariant(rows)


async def test_the_index_refuses_a_second_unreleased_row(_embedder: None) -> None:
    """The second line under Lease.sym's ``ONE_LIVE_LEASE``: the index
    ``uq_task_leases_live`` refuses a second unreleased row written behind
    the services' back. The theorem does not rest on it; the row lock and
    the steps do (``test_two_pulls_at_once_do_not_receive_the_same_task``,
    ``test_a_pull_and_an_acquire_of_one_task_at_once_one_holds``).

    Observed failing on 2026-12-09 against a database with the index
    dropped: the second row was inserted."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    w = await o.worker("holder")
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        lease = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w
        )
    with pytest.raises(sa.exc.IntegrityError) as refused:
        as_owner(
            TaskLease.__table__.insert().values(
                id=uuid.uuid4(),
                org_id=o.org,
                task_id=task_id,
                holder_worker_id=w,
                holder_user_id=o.user,
                expires_at=lease.expires_at,
                fence=lease.fence,
            )
        )
    assert "uq_task_leases_live" in str(refused.value)
    _assert_invariant(await _rows(o, task_id))


async def test_a_takes_deadline_is_its_ttl_from_the_recorded_start(_embedder: None) -> None:
    """Lease.sym, ``TAKE_TTL`` and ``PULL_TTL``: ``expires_at - acquired_at``
    is the TTL asked for, to the microsecond, through acquire and through
    pull.

    Observed failing on 2026-12-09 with ``_now`` reading the server's clock,
    as before the thirteenth verification of task b871a510: the difference
    was the TTL plus the time between the two reads."""
    o = await _org()
    taken, pulled = await o.task(), await o.task()
    for t in (taken, pulled):
        await o.move(PERSON, t, "working")
    w = await o.worker("holder")
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        a = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=taken, worker_id=w, ttl_seconds=600
        )
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        _, p = await leases_svc.pull(
            s,
            org_id=o.org,
            actor_id=o.user,
            state_id=o.states["working"],
            worker_id=w,
            ttl_seconds=900,
        )
    assert p.task_id == pulled
    assert a.expires_at - a.acquired_at == dt.timedelta(seconds=600)
    assert p.expires_at - p.acquired_at == dt.timedelta(seconds=900)


async def test_a_renewal_counts_its_ttl_from_the_renewal_and_keeps_the_start(
    _embedder: None,
) -> None:
    """Lease.sym, ``RENEW_TTL``: a renewal's deadline is its TTL counted from
    ``renewed_at``, and ``acquired_at`` does not move, so ``expires_at -
    acquired_at`` is the time held until the renewal plus its TTL.

    Observed failing on 2026-12-09 with ``_extend`` writing ``renewed_at``
    from the server's clock: the deadline and the renewal were 299.99
    seconds apart, not the TTL."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    w = await o.worker("holder")
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        lease = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, ttl_seconds=600
        )
    start = lease.acquired_at
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        renewed = await leases_svc.renew(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            worker_id=w,
            ttl_seconds=300,
            fence=lease.fence,
        )
    assert renewed.renewed_at is not None
    assert renewed.acquired_at == start
    assert renewed.renewed_at > start
    assert renewed.expires_at - renewed.renewed_at == dt.timedelta(seconds=300)


async def test_the_deadline_does_not_read_the_servers_clock(
    _embedder: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lease.sym, ``D1_BREAKS``: with the server's clock an hour ahead of the
    database's, a take still records ``expires_at - acquired_at`` as its
    TTL, because the deadline is counted from the database's clock, the one
    ``acquired_at`` is written by.

    Observed failing on 2026-12-09 with ``_now`` returning
    ``dt.datetime.now(dt.UTC)`` (the code of defect D1): the difference was
    the TTL plus an hour."""

    class _Ahead(dt.datetime):
        @classmethod
        def now(cls, tz: dt.tzinfo | None = None) -> _Ahead:  # type: ignore[override]
            real = dt.datetime.now(tz)
            return cls.fromtimestamp(real.timestamp() + 3600, tz)

    monkeypatch.setattr(
        leases_svc,
        "dt",
        types.SimpleNamespace(datetime=_Ahead, timedelta=dt.timedelta, UTC=dt.UTC),
    )
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    w = await o.worker("holder")
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        lease = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, ttl_seconds=600
        )
    assert lease.expires_at - lease.acquired_at == dt.timedelta(seconds=600)


async def test_a_models_take_records_a_deadline_within_the_budget(_embedder: None) -> None:
    """Lease.sym, ``TAKE_WITHIN_BUDGET`` and ``TAKE_WITHIN_ENABLED``: on a
    task with 120 seconds of budget, of which an earlier possession spent
    50, a model asking a day is granted the 70 left, and the row records it
    as ``expires_at - acquired_at``: the deadline plus what the rows spent
    is the budget (``GRANT`` of ``LTAKE``, the clamp of ``_admit``). A model
    asking less than is left is granted what it asked.

    Observed failing on 2026-12-09 with the budget's bound removed from
    ``_admit``: the row recorded a day."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _budget_seconds(o, task_id, 120)
    w = await o.worker("holder")
    await _spent_before(o, task_id, w, 50)
    assert (await _state(o, task_id)).spend.seconds == 50
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        lease = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, ttl_seconds=86400
        )
    assert lease.expires_at - lease.acquired_at == dt.timedelta(seconds=120 - 50)

    within = await o.task()
    await o.move(PERSON, within, "working")
    await _budget_seconds(o, within, 120)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        asked = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=within, worker_id=w, ttl_seconds=60
        )
    assert asked.expires_at - asked.acquired_at == dt.timedelta(seconds=60)


async def test_a_models_pull_records_a_deadline_within_the_budget(_embedder: None) -> None:
    """Lease.sym, ``PULL_WITHIN_BUDGET``: the take of a pull is clamped as
    acquire's is. On a task with 120 seconds of budget, of which an earlier
    possession spent 50, a model pulling with a day asked is granted 70.

    Observed failing on 2026-12-12 with ``min(ttl, seconds_left)`` taken out
    of ``_admit``: the row recorded a day."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _budget_seconds(o, task_id, 120)
    w = await o.worker("holder")
    await _spent_before(o, task_id, w, 50)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        got, lease = await leases_svc.pull(
            s,
            org_id=o.org,
            actor_id=o.user,
            state_id=o.states["working"],
            worker_id=w,
            ttl_seconds=86400,
        )
    assert got.id == task_id
    assert lease.expires_at - lease.acquired_at == dt.timedelta(seconds=120 - 50)


def _held_for(lease: TaskLease, seconds: int) -> None:
    # The time held, planted: the application never moves a start.
    as_owner(
        TaskLease.__table__.update()
        .where(TaskLease.id == lease.id)
        .values(acquired_at=sa.func.now() - dt.timedelta(seconds=seconds))
    )


async def test_a_models_renewal_records_a_deadline_within_the_budget(_embedder: None) -> None:
    """Lease.sym, ``RENEW_WITHIN_BUDGET`` and ``RENEW_WITHIN_ENABLED``: on a
    task with 600 seconds of budget, of which an earlier possession spent
    300, a model's renewal a hundred seconds after its take is granted, and
    its deadline counted from the take, with the 300 of the other
    possession, is within the budget (460). A renewal that would pass it
    (300 + 250 + 60) is refused and the possession ended (``WITHIN`` of
    ``LRENEW`` false, so ``LENDS``), and no live row records a deadline past
    the budget.

    Observed failing on 2026-12-09 with ``renewal_over_budget`` answering
    None: the second renewal was granted past the budget."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _budget_seconds(o, task_id, 600)
    w = await o.worker("holder")
    await _spent_before(o, task_id, w, 300)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        lease = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, ttl_seconds=60
        )

    _held_for(lease, 100)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        renewed = await leases_svc.renew(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, ttl_seconds=60
        )
    assert renewed.renewed_at is not None
    assert renewed.expires_at - renewed.renewed_at == dt.timedelta(seconds=60)
    granted = _seconds(renewed.expires_at, renewed.acquired_at)
    assert 160 <= granted and 300 + granted <= 600

    _held_for(lease, 250)
    with pytest.raises(ConflictError) as refused:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await leases_svc.renew(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, ttl_seconds=60
            )
    assert refused.value.code == MessageCode.LEASE_BUDGET_SPENT
    rows = await _rows(o, task_id)
    assert [r for r in rows if r.released_at is None] == []
    assert rows[-1].id == lease.id


async def test_a_models_acquire_again_records_a_deadline_within_the_budget(
    _embedder: None,
) -> None:
    """Lease.sym, ``EXTEND_WITHIN_BUDGET``: the holder acquiring again what
    it holds extends it as a renewal does, within the budget or not at all.
    On a task with 600 seconds of budget, of which an earlier possession
    spent 300, acquiring again a hundred seconds after the take is granted
    (460 in all); two hundred and fifty seconds after, with a minute asked,
    it would pass the budget, and the possession is ended instead.

    Observed failing on 2026-12-12 with ``renewal_over_budget`` answering
    None: the second acquire extended the lease past the budget."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _budget_seconds(o, task_id, 600)
    w = await o.worker("holder")
    await _spent_before(o, task_id, w, 300)

    async def acquire() -> TaskLease:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            return await leases_svc.acquire(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, ttl_seconds=60
            )

    lease = await acquire()
    _held_for(lease, 100)
    again = await acquire()
    assert again.id == lease.id
    granted = _seconds(again.expires_at, again.acquired_at)
    assert 160 <= granted and 300 + granted <= 600

    _held_for(lease, 250)
    with pytest.raises(ConflictError) as refused:
        await acquire()
    assert refused.value.code == MessageCode.LEASE_BUDGET_SPENT
    assert [r for r in await _rows(o, task_id) if r.released_at is None] == []


async def test_a_models_take_counts_an_unreleased_rows_spend_up_to_now(_embedder: None) -> None:
    """Lease.sym, ``TAKE_WITHIN_BUDGET`` over a row that ``HELD_TO`` counts
    to the instant of the step: the spend is ``coalesce(released_at, now) -
    acquired_at``, and a row that expired and was never released spends up
    to now, not nothing. On a task with 120 seconds of budget, another
    worker's possession taken 100 seconds ago and expired unreleased, a
    model asking a day is granted what the budget leaves after those 100
    seconds, and the rows, the expired one ended by the take, hold no more
    than the budget.

    ``acquire`` counts the spend (``_admit``) before it ends the expired row
    it found (``_reclaim_expired``), so the row is unreleased when it is
    counted. Observed failing on 2026-12-12 with ``spent`` summing
    ``released_at - acquired_at`` alone: the take was granted the whole 120
    and the rows held 220 (third round of task df71c84f)."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _budget_seconds(o, task_id, 120)
    gone = await o.worker("gone")
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        expired = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=gone, ttl_seconds=60
        )
    as_owner(
        TaskLease.__table__.update()
        .where(TaskLease.id == expired.id)
        .values(
            acquired_at=sa.func.now() - dt.timedelta(seconds=100),
            expires_at=sa.func.now() - dt.timedelta(seconds=1),
        )
    )
    w = await o.worker("holder")
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        lease = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, ttl_seconds=86400
        )
    rows = await _rows(o, task_id)
    _assert_invariant(rows)
    ended = next(r for r in rows if r.id == expired.id)
    assert ended.released_at is not None
    before = _seconds(ended.released_at, ended.acquired_at)
    granted = _seconds(lease.expires_at, lease.acquired_at)
    assert 100 <= before and before + granted <= 120, (before, granted)
    assert granted >= 18, granted


async def test_a_renewal_to_exactly_the_budget_is_within_it_and_a_microsecond_more_is_not(
    _embedder: None,
) -> None:
    """Lease.sym, ``WITHIN`` of ``LRENEW`` and ``LEXTEND``, at its boundary:
    the other rows' spend plus the new deadline less the row's start equal
    to the budget extends (``RENEW_WITHIN_ENABLED``), one microsecond more
    ends the possession. The sum is the rows' to the microsecond, rounded up
    once: 300.5 spent before and a deadline 159.6 seconds past the start
    hold 460.1, over a budget of 460.

    ``renewal_over_budget`` is asked with the deadline directly, because a
    renewal's deadline is counted from the database's clock at the renewal,
    which a test cannot fix to the microsecond; ``renew`` and ``acquire``
    take their deadline from it (``_admit``), as the tests above show.
    Observed failing on 2026-12-12 with ``would <= budget`` turned into
    ``<`` (the equality refused), and with the two terms truncated to whole
    seconds as before this round (300 + 159 = 459 extended past the budget;
    second verification of task df71c84f)."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _budget_seconds(o, task_id, 460)
    w = await o.worker("holder")
    await _spent_before(o, task_id, w, 300.5)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        lease = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, ttl_seconds=60
        )

    async def over(held: dt.timedelta) -> dict[str, Any] | None:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            return await esc_svc.renewal_over_budget(s, lease=lease, until=lease.acquired_at + held)

    assert await over(dt.timedelta(seconds=159.5)) is None
    exceeded = await over(dt.timedelta(seconds=159.5, microseconds=1))
    assert exceeded == {"over": {"seconds": {"would_hold": 461, "budget": 460}}}
    assert await over(dt.timedelta(seconds=159.6)) is not None
