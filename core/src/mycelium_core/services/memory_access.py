"""Access counting of memory blobs, off the read path (docs/adr/0110).

A search records which blobs it returned (``record``): one INSERT into the
append-only ``memory_blob_accesses``, which takes no lock on any blob row.
``fold`` is the only code that writes the counters on ``memory_blobs``
(``access_count``, ``access_score``, ``last_accessed_at``), and it is a
single writer per workspace (a transaction-scoped advisory lock) that locks
the blob rows it updates in ascending id order before touching them.

Why not keep the update in the search and only order it (task d997654d,
measured on Postgres 16, 32 concurrent searches over 20 overlapping blobs):
the multi-row ``UPDATE ... WHERE id IN (...)`` the search ran deadlocked in
every one of ten runs (1 to 45 searches of 256 per run). Ordering the locks
would remove the cycle, but every search would still hold a row lock on each
hit until it commits, so searches that share a hit queue behind each other,
and every hit would still rewrite the whole blob row (text, both embeddings,
the stored tsvectors) once per search. Appending a row costs neither.

What a reader gets: ``access_counts`` adds the pending rows to the folded
column, so the count a caller sees is exact at any moment, whether or not
the worker has run. ``recompute_tier`` folds before it reads, so the decay
works on exact values. What is not exact between folds is the raw
``memory_blobs.access_count`` column read without either; no reader does.

A row whose blob was deleted before the fold is dropped by the fold: it
carries a blob id and a time, never content, and lives at most one fold
interval (``memory_access_fold_interval_seconds``) after the blob is gone.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.models.memory_blob_access import MemoryBlobAccess


@dataclass(frozen=True)
class FoldReport:
    claimed: int  # access rows taken out of the queue
    applied: int  # of those, the ones whose blob still exists
    dropped: int  # of those, the ones whose blob is gone


def _fold_lock_key(org_id: uuid.UUID) -> str:
    return f"memory_blob_accesses.fold:{org_id}"


async def record(session: AsyncSession, *, org_id: uuid.UUID, blob_ids: Iterable[uuid.UUID]) -> int:
    """Record one access per distinct blob a search returned. Append only: no
    read, and no lock on the blob table. Returns how many rows it wrote."""
    distinct = list(dict.fromkeys(blob_ids))
    if not distinct:
        return 0
    await session.execute(
        insert(MemoryBlobAccess), [{"org_id": org_id, "blob_id": b} for b in distinct]
    )
    return len(distinct)


async def fold(
    session: AsyncSession, *, org_id: uuid.UUID, limit: int, wait: bool = True
) -> FoldReport | None:
    """Move up to ``limit`` pending accesses of one workspace into the blob
    counters, oldest first, in the caller's transaction: if it rolls back,
    the accesses are still pending and nothing is counted twice or lost.

    ``wait=False`` returns None when another fold of the same workspace holds
    the lock (the worker skips and comes back); ``wait=True`` queues behind
    it (a reader that needs exact counters, ``recompute_tier``)."""
    if wait:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": _fold_lock_key(org_id)},
        )
    else:
        got = (
            await session.execute(
                text("SELECT pg_try_advisory_xact_lock(hashtextextended(:k, 0))"),
                {"k": _fold_lock_key(org_id)},
            )
        ).scalar()
        if not got:
            return None
    return await _claim_and_apply(session, org_id=org_id, limit=limit)


async def _claim_and_apply(session: AsyncSession, *, org_id: uuid.UUID, limit: int) -> FoldReport:
    claimed = (
        await session.execute(
            text(
                """
                WITH claimed AS (
                    DELETE FROM memory_blob_accesses
                     WHERE id IN (SELECT id FROM memory_blob_accesses
                                   WHERE org_id = :org ORDER BY id LIMIT :lim)
                    RETURNING blob_id, accessed_at
                )
                SELECT blob_id, count(*) AS n, max(accessed_at) AS last
                  FROM claimed GROUP BY blob_id ORDER BY blob_id
                """
            ),
            {"org": org_id, "lim": limit},
        )
    ).all()
    total = sum(int(r.n) for r in claimed)
    if not claimed:
        return FoldReport(claimed=0, applied=0, dropped=0)
    # The lock order is the deadlock guarantee: every fold takes its blob
    # rows in ascending id, so two transactions that lock rows this way
    # never wait on each other in a cycle. The UPDATE below then only
    # touches rows this transaction already holds.
    live = set(
        (
            await session.execute(
                text(
                    "SELECT id FROM memory_blobs WHERE org_id = :org AND id = ANY(:ids) "
                    "ORDER BY id FOR NO KEY UPDATE"
                ),
                {"org": org_id, "ids": [r.blob_id for r in claimed]},
            )
        )
        .scalars()
        .all()
    )
    rows = [r for r in claimed if r.blob_id in live]
    if rows:
        await session.execute(
            text(
                """
                UPDATE memory_blobs b
                   SET access_count = b.access_count + v.n,
                       access_score = b.access_score + v.n,
                       last_accessed_at = GREATEST(b.last_accessed_at, v.last)
                  FROM unnest(CAST(:ids AS uuid[]), CAST(:ns AS integer[]),
                              CAST(:lasts AS timestamptz[])) AS v(id, n, last)
                 WHERE b.org_id = :org AND b.id = v.id
                """
            ),
            {
                "org": org_id,
                "ids": [r.blob_id for r in rows],
                "ns": [int(r.n) for r in rows],
                "lasts": [r.last for r in rows],
            },
        )
    applied = sum(int(r.n) for r in rows)
    return FoldReport(claimed=total, applied=applied, dropped=total - applied)


async def fold_all(session: AsyncSession, *, org_id: uuid.UUID, batch: int = 5000) -> int:
    """Fold every pending access of the workspace, waiting for a concurrent
    fold if there is one. For a reader that decides on the counters."""
    folded = 0
    while True:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": _fold_lock_key(org_id)},
        )
        report = await _claim_and_apply(session, org_id=org_id, limit=batch)
        folded += report.claimed
        if report.claimed < batch:
            return folded


async def access_counts(
    session: AsyncSession, *, org_id: uuid.UUID, blobs: Sequence[MemoryBlob]
) -> dict[uuid.UUID, int]:
    """The exact access count of each blob: what is folded into the row plus
    what is still pending."""
    counts = {b.id: int(b.access_count) for b in blobs}
    if not counts:
        return counts
    pending = await session.execute(
        text(
            "SELECT blob_id, count(*) AS n FROM memory_blob_accesses "
            "WHERE org_id = :org AND blob_id = ANY(:ids) GROUP BY blob_id"
        ),
        {"org": org_id, "ids": list(counts)},
    )
    for r in pending:
        counts[r.blob_id] += int(r.n)
    return counts
