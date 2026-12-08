"""Access counting of memory blobs, off the read path (task d997654d,
docs/adr/0110).

Each search used to bump ``memory_blobs.access_count`` with one multi-row
``UPDATE ... WHERE id IN (...)`` inside the search transaction, so it held a
row lock on every hit until commit. Two searches whose hits overlapped took
those locks in different orders and Postgres killed one of them with
``deadlock_detected``: a read failed because of a counter.

Observed failing against 8d8d3452 (the stage before this change), on
Postgres 16 with this file's ``test_concurrent_overlapping_searches_never_deadlock``:
10 runs of 10 failed, 1 to 45 deadlocked searches of 256 per run (128 of
2560). ``test_a_search_holds_no_lock_on_the_blobs_it_returns`` failed in the
same 10 runs with ``LockNotAvailableError``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import random
import uuid
from collections import Counter

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.models.memory_blob_access import MemoryBlobAccess
from mycelium_core.services import memory as mem
from mycelium_core.services import memory_access
from mycelium_core.services.auth import signup
from mycelium_worker import memory_access as fold_worker

_FAKE = FakeEmbedder()
_WORDS = [f"tok{i:02d}" for i in range(12)]


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="ACCESS",
        )
    return r.org_id, r.user_id


async def _seed(org: uuid.UUID, user: uuid.UUID, project: uuid.UUID, n: int) -> list[uuid.UUID]:
    rng = random.Random(7)  # noqa: S311 -- a seeded workload, not a secret
    ids: list[uuid.UUID] = []
    async with tenant_session(str(org), str(user)) as s:
        for i in range(n):
            words = " ".join(rng.sample(_WORDS, 6))
            b = await mem.write_blob(
                s,
                org_id=org,
                actor_id=user,
                project_id=project,
                text_body=f"blob {i} {words}",
                operation_id=f"seed-{i}",
                embedder=_FAKE,
            )
            ids.append(b.id)
        # A write counts as the blob's first access; zero it so every count
        # below is the searches' alone.
        await s.execute(
            text("UPDATE memory_blobs SET access_count = 0 WHERE org_id = :org AND id = ANY(:ids)"),
            {"org": org, "ids": ids},
        )
    return ids


def _is_deadlock(exc: BaseException) -> bool:
    orig = getattr(exc, "orig", None)
    return "deadlock" in f"{type(orig).__name__} {orig} {exc}".lower()


async def _retrieve(s, org: uuid.UUID, user: uuid.UUID, project: uuid.UUID, query: str):
    return await mem.retrieve(
        s,
        org_id=org,
        actor_id=user,
        project_id=project,
        query=query,
        operation_id=f"q-{uuid.uuid4()}",
        embedder=_FAKE,
        limit=10,
    )


_slots: dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}


def _in_flight() -> asyncio.Semaphore:
    """Searches past the engine's pool ceiling wait for a connection anyway;
    queueing them here instead of in the pool keeps a loaded test host from
    turning that wait into a pool timeout. The database sees the same number
    of concurrent transactions either way."""
    loop = asyncio.get_running_loop()
    if loop not in _slots:
        settings = get_settings()
        _slots[loop] = asyncio.Semaphore(settings.db_pool_size + settings.db_max_overflow)
    return _slots[loop]


async def _search(
    org: uuid.UUID, user: uuid.UUID, project: uuid.UUID, query: str
) -> list[uuid.UUID] | None:
    """One search in its own transaction. The blob ids it returned, or None
    if Postgres killed it as a deadlock victim."""
    try:
        async with _in_flight(), tenant_session(str(org), str(user)) as s:
            hits = await _retrieve(s, org, user, project, query)
            # The rest of a request runs in the same transaction after the
            # search returns (projection, audit, the response): hold it open
            # for that long, so the window a lock is held in is a real one.
            await asyncio.sleep(0.02)
    except DBAPIError as exc:
        if _is_deadlock(exc):
            return None
        raise
    return list(dict.fromkeys(h.blob.id for h in hits))


async def _folded(org: uuid.UUID, user: uuid.UUID, ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    async with tenant_session(str(org), str(user)) as s:
        rows = await s.execute(
            select(MemoryBlob.id, MemoryBlob.access_count).where(MemoryBlob.id.in_(ids))
        )
        return {r.id: int(r.access_count) for r in rows}


async def _pending(org: uuid.UUID, user: uuid.UUID) -> int:
    async with tenant_session(str(org), str(user)) as s:
        return int(
            (await s.execute(select(func.count()).select_from(MemoryBlobAccess))).scalar_one()
        )


# -- the defect -----------------------------------------------------------


async def test_concurrent_overlapping_searches_never_deadlock() -> None:
    """32 searches at once, eight rounds, over twenty blobs that every query
    reaches through different shared words, so the hit sets overlap and come
    back in different orders. Not one may die of a deadlock, and once folded
    every blob counts exactly the searches that returned it."""
    org, user = await _org()
    project = uuid.uuid4()
    ids = await _seed(org, user, project, 20)
    rng = random.Random(42)  # noqa: S311 -- a seeded workload, not a secret
    outcomes: list[list[uuid.UUID] | None] = []
    for _round in range(8):
        queries = [" ".join(rng.sample(_WORDS, 3)) for _ in range(32)]
        outcomes += await asyncio.gather(*(_search(org, user, project, q) for q in queries))
    deadlocks = sum(1 for o in outcomes if o is None)
    assert deadlocks == 0, f"{deadlocks} of {len(outcomes)} searches deadlocked"

    expected = Counter(b for o in outcomes if o for b in o)
    async with tenant_session(str(org), str(user)) as s:
        await memory_access.fold_all(s, org_id=org)
    folded = await _folded(org, user, ids)
    assert {b: n for b, n in folded.items() if n} == dict(expected)
    assert await _pending(org, user) == 0


async def test_a_search_holds_no_lock_on_the_blobs_it_returns() -> None:
    """The deterministic form of the defect: while a search transaction is
    still open, another transaction can lock every blob it returned without
    waiting."""
    org, user = await _org()
    project = uuid.uuid4()
    await _seed(org, user, project, 6)
    async with tenant_session(str(org), str(user)) as s:
        hits = await _retrieve(s, org, user, project, "tok01 tok02 tok03")
        assert hits
        async with tenant_session(str(org), str(user)) as other:
            locked = (
                await other.execute(
                    text(
                        "SELECT id FROM memory_blobs WHERE id = ANY(:ids) "
                        "ORDER BY id FOR UPDATE NOWAIT"
                    ),
                    {"ids": [h.blob.id for h in hits]},
                )
            ).all()
            assert len(locked) == len({h.blob.id for h in hits})


# -- what a reader gets ----------------------------------------------------


async def test_a_reader_sees_the_exact_count_before_any_fold() -> None:
    org, user = await _org()
    project = uuid.uuid4()
    await _seed(org, user, project, 4)
    seen: Counter[uuid.UUID] = Counter()
    for q in ("tok01 tok02", "tok03 tok04", "tok01 tok05"):
        hits = await _search(org, user, project, q)
        assert hits is not None
        seen.update(hits)
    async with tenant_session(str(org), str(user)) as s:
        blobs = list(
            (await s.execute(select(MemoryBlob).where(MemoryBlob.id.in_(list(seen)))))
            .scalars()
            .all()
        )
        assert all(b.access_count == 0 for b in blobs)  # nothing folded yet
        counts = await memory_access.access_counts(s, org_id=org, blobs=blobs)
    assert counts == dict(seen)


async def test_one_search_counts_a_blob_once() -> None:
    """The update this replaces counted a blob once per search, however many
    chunks of it the search returned."""
    org, user = await _org()
    project = uuid.uuid4()
    [blob] = await _seed(org, user, project, 1)
    async with tenant_session(str(org), str(user)) as s:
        written = await memory_access.record(s, org_id=org, blob_ids=[blob, blob, blob])
    assert written == 1
    assert await _pending(org, user) == 1


async def test_tier_recompute_folds_before_it_decides() -> None:
    org, user = await _org()
    project = uuid.uuid4()
    ids = await _seed(org, user, project, 3)
    for _ in range(6):
        assert await _search(org, user, project, "tok01 tok02 tok03") is not None
    async with tenant_session(str(org), str(user)) as s:
        # Thresholds a blob reaches only by counting its accesses (just under
        # the integer: the decay of a few seconds takes a hair off the count).
        await mem.recompute_tier(s, org_id=org, hot_threshold=5.5, warm_threshold=0.5)
        tiers = dict(
            (await s.execute(select(MemoryBlob.id, MemoryBlob.tier).where(MemoryBlob.id.in_(ids))))
            .tuples()
            .all()
        )
    folded = await _folded(org, user, ids)
    assert await _pending(org, user) == 0
    for b in ids:
        assert tiers[b] == ("hot" if folded[b] >= 6 else "warm" if folded[b] >= 1 else "cold")
    assert any(n >= 6 for n in folded.values())


async def test_fold_never_moves_last_access_backwards() -> None:
    """A transaction that started earlier can record its access after a later
    one was folded: the fold keeps the latest time, not the last row's."""
    org, user = await _org()
    project = uuid.uuid4()
    [blob] = await _seed(org, user, project, 1)
    recent = dt.datetime.now(tz=dt.UTC)
    older = recent - dt.timedelta(hours=1)
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(
            MemoryBlobAccess.__table__.insert(),
            [{"org_id": org, "blob_id": blob, "accessed_at": recent}],
        )
        await memory_access.fold_all(s, org_id=org)
        await s.execute(
            MemoryBlobAccess.__table__.insert(),
            [{"org_id": org, "blob_id": blob, "accessed_at": older}],
        )
        await memory_access.fold_all(s, org_id=org)
        row = (
            await s.execute(
                select(MemoryBlob.access_count, MemoryBlob.last_accessed_at).where(
                    MemoryBlob.id == blob
                )
            )
        ).one()
    assert row.access_count == 2
    assert row.last_accessed_at == recent


# -- attacks ---------------------------------------------------------------


async def test_a_search_that_fails_records_nothing() -> None:
    """A search whose transaction rolls back returned nothing to anyone, and
    counts nothing."""
    org, user = await _org()
    project = uuid.uuid4()
    await _seed(org, user, project, 3)

    class _Abort(Exception):
        pass

    with pytest.raises(_Abort):
        async with tenant_session(str(org), str(user)) as s:
            assert await _retrieve(s, org, user, project, "tok01 tok02")
            raise _Abort
    assert await _pending(org, user) == 0


async def test_a_cancelled_search_records_nothing() -> None:
    org, user = await _org()
    project = uuid.uuid4()
    await _seed(org, user, project, 3)
    returned = asyncio.Event()

    async def _slow_request() -> None:
        async with tenant_session(str(org), str(user)) as s:
            assert await _retrieve(s, org, user, project, "tok01 tok02")
            returned.set()
            await asyncio.sleep(30)  # the rest of the request, cancelled

    task = asyncio.create_task(_slow_request())
    await asyncio.wait_for(returned.wait(), timeout=30)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _pending(org, user) == 0


async def test_an_access_to_a_blob_deleted_before_the_fold_is_dropped() -> None:
    org, user = await _org()
    project = uuid.uuid4()
    ids = await _seed(org, user, project, 3)
    hits = await _search(org, user, project, "tok01 tok02 tok03")
    assert hits
    gone = hits[0]
    async with tenant_session(str(org), str(user)) as s:
        await mem.delete_blob(s, org_id=org, actor_id=user, blob_id=gone)
    async with tenant_session(str(org), str(user)) as s:
        report = await memory_access.fold(s, org_id=org, limit=100)
    assert report is not None
    assert (report.claimed, report.applied, report.dropped) == (len(hits), len(hits) - 1, 1)
    assert await _pending(org, user) == 0
    folded = await _folded(org, user, ids)
    assert gone not in folded
    assert all(folded[b] == 1 for b in hits[1:])


async def test_accesses_stay_in_their_workspace() -> None:
    """Row-level security binds an access to its workspace: another workspace
    neither sees it, nor folds it, nor can write one in the first's name."""
    org_a, user_a = await _org()
    org_b, user_b = await _org()
    project = uuid.uuid4()
    ids = await _seed(org_a, user_a, project, 3)
    assert await _search(org_a, user_a, project, "tok01 tok02 tok03")
    pending_a = await _pending(org_a, user_a)
    assert pending_a > 0
    assert await _pending(org_b, user_b) == 0
    async with tenant_session(str(org_b), str(user_b)) as s:
        report = await memory_access.fold(s, org_id=org_b, limit=100)
        assert report is not None and report.claimed == 0
        # Asking to fold the other workspace from this one reaches no row.
        report = await memory_access.fold(s, org_id=org_a, limit=100)
        assert report is not None and report.claimed == 0
    assert await _pending(org_a, user_a) == pending_a
    with pytest.raises(DBAPIError, match="row-level security"):
        async with tenant_session(str(org_b), str(user_b)) as s:
            await memory_access.record(s, org_id=org_a, blob_ids=[ids[0]])


async def test_folds_of_one_workspace_never_run_together() -> None:
    """A second fold that does not wait skips while the first is open, so
    the worker on two replicas cannot double-count or deadlock on itself."""
    org, user = await _org()
    project = uuid.uuid4()
    await _seed(org, user, project, 3)
    assert await _search(org, user, project, "tok01 tok02 tok03")
    async with tenant_session(str(org), str(user)) as first:
        report = await memory_access.fold(first, org_id=org, limit=100)
        assert report is not None and report.claimed > 0
        async with tenant_session(str(org), str(user)) as second:
            await second.execute(text("SET LOCAL statement_timeout = '5s'"))
            assert await memory_access.fold(second, org_id=org, limit=100, wait=False) is None


async def test_fold_takes_blob_locks_in_ascending_id_order() -> None:
    """The fold locks blob rows in ascending id. A writer that also goes in
    ascending id and holds the first row while the fold starts finishes
    without a deadlock: the fold waits on the first row holding nothing.
    In any other order the fold would hold the second row, the writer would
    wait on it, and Postgres would kill one of them."""
    org, user = await _org()
    project = uuid.uuid4()
    ids = sorted(await _seed(org, user, project, 2))
    low, high = ids
    async with tenant_session(str(org), str(user)) as s:
        await memory_access.record(s, org_id=org, blob_ids=[low, high])

    async def _fold() -> None:
        async with tenant_session(str(org), str(user)) as s:
            await memory_access.fold_all(s, org_id=org)

    async with tenant_session(str(org), str(user)) as writer:
        await writer.execute(
            text("SELECT id FROM memory_blobs WHERE id = :id FOR NO KEY UPDATE"), {"id": low}
        )
        folding = asyncio.create_task(_fold())
        await asyncio.sleep(0.5)  # the fold is now waiting, on low or beyond it
        await writer.execute(
            text("SELECT id FROM memory_blobs WHERE id = :id FOR NO KEY UPDATE"), {"id": high}
        )
    await asyncio.wait_for(folding, timeout=30)
    assert await _folded(org, user, ids) == {low: 1, high: 1}


async def test_searches_racing_the_fold_lose_and_double_count_nothing() -> None:
    """Folds running while searches record: the final count is exact."""
    org, user = await _org()
    project = uuid.uuid4()
    ids = await _seed(org, user, project, 12)
    rng = random.Random(3)  # noqa: S311 -- a seeded workload, not a secret
    stop = asyncio.Event()

    async def _folder() -> None:
        while not stop.is_set():
            async with tenant_session(str(org), str(user)) as s:
                await memory_access.fold(s, org_id=org, limit=7, wait=False)
            await asyncio.sleep(0)

    folders = [asyncio.create_task(_folder()) for _ in range(2)]
    outcomes: list[list[uuid.UUID] | None] = []
    for _ in range(4):
        qs = [" ".join(rng.sample(_WORDS, 3)) for _ in range(16)]
        outcomes += await asyncio.gather(*(_search(org, user, project, q) for q in qs))
    stop.set()
    await asyncio.gather(*folders)
    assert all(o is not None for o in outcomes)
    async with tenant_session(str(org), str(user)) as s:
        await memory_access.fold_all(s, org_id=org)
    expected = Counter(b for o in outcomes if o for b in o)
    folded = await _folded(org, user, ids)
    assert {b: n for b, n in folded.items() if n} == dict(expected)


async def test_worker_folds_every_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    org, user = await _org()
    project = uuid.uuid4()
    ids = await _seed(org, user, project, 3)
    hits = await _search(org, user, project, "tok01 tok02 tok03")
    assert hits

    async def _only_this_org() -> list[uuid.UUID]:
        return [org]

    monkeypatch.setattr(fold_worker, "_all_workspaces", _only_this_org)
    assert await fold_worker.run_once() == len(hits)
    assert await _pending(org, user) == 0
    folded = await _folded(org, user, ids)
    assert all(folded[b] == 1 for b in hits)
