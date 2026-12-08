# ADR-0110: A search records accesses and never locks a blob

Status: Accepted (2026-12-08; task d997654d, branch 2.6; migration 0069).
Relates to: [ADR-0016](0016-memory-human-tiering-and-rag-alignment.md) (the tier
decay that reads the access counters).

This record says where the access counters of a memory blob are written,
by whom, and what a reader of them gets.

## Context

Every search ended with `AccessCounterStage`, which ran one
`UPDATE memory_blobs SET access_count = access_count + 1, ... WHERE id IN (...)`
over its hits inside the search transaction. Each hit stayed locked until
the search committed. Two searches whose hits overlapped took those locks in
different orders, and Postgres failed one of them with `deadlock_detected`.
The independent verification of 6 December found it in the scenario run
(two runs of two); a test with 32 concurrent searches over 20 overlapping
blobs reproduced it in ten runs of ten on revision 8d8d3452, 1 to 45 searches
of 256 failing per run.

The counters (`access_count`, `access_score`, `last_accessed_at`) are read
by the tier recompute (`memory.recompute_tier`, by request or by the garden
sweep) and shown by the memory API as `access_count`. Ranking reads none of
them.

## Decision

**The read path only appends.** A search inserts one row per distinct blob
it returned into `memory_blob_accesses` (workspace, blob id, time). An
INSERT takes no lock on any blob row, so no two searches wait on each other.
The table has no foreign key to the blob, because checking one would lock
the blob row from the read path again.

**One writer folds.** `memory_access.fold` moves pending rows into the blob
counters: under a transaction-scoped advisory lock per workspace, it claims
a bounded batch (oldest first) by deleting it, locks the blob rows in
ascending id, and updates them from the aggregated batch. Claim and update
are one transaction, so a failed fold leaves the accesses pending. Rows of
a blob deleted meanwhile are dropped. The worker runs it on every workspace
every `memory_access_fold_interval_seconds` (60), never waiting for a fold
already running elsewhere.

**Readers get exact values.** The API adds the pending rows to the folded
column (`memory_access.access_counts`); the tier recompute folds everything
first. The interval bounds the queue's size, and how long a row of a deleted
blob (an id and a time, no content) outlives its blob, not the accuracy of
what is read.

## Consequences

- A search can no longer fail because of a counter. On the deterministic
  check, a transaction can lock every blob an open search returned without
  waiting.
- A search no longer rewrites each hit's row (text, two embeddings, stored
  tsvectors) to change one integer; it writes one small row per hit.
  Measured with old and new rounds interleaved in one process (20 blobs, a
  host under load, so the absolute times are inflated for both): at 32
  concurrent searches, p95 6.5 s and 13 deadlocks of 320 before, 5.1 s and
  none after; at 8, p95 1.9 s before, 1.4 s after.
- An aborted or cancelled search records nothing, as before.
- `memory_blobs.access_count` read directly lags by up to one fold
  interval. Every reader in the code goes through one of the two paths above.
- A workspace with no owner is skipped by the worker (as by every sweep
  that opens a tenant session); its accesses are folded by the next tier
  recompute.

## Alternatives rejected

- **Keep the update in the search, lock in id order** (`ORDER BY id FOR
  UPDATE`, or one `UPDATE ... FROM` sorted values). Removes the cycle but
  not the lock: every search still holds a row lock per hit until it
  commits, so searches that share a hit serialise, and every hit still
  rewrites the blob row.
- **Update in a separate transaction after the search.** Still a row lock
  per hit taken by every search, still needs an order, and a second
  connection per search; it only moves the contention.
- **One counter row per blob in a side table, updated by the search.** The
  same row lock on a narrower row: contention and the need for an order
  remain.
- **Retry the search on deadlock.** Hides the failure and multiplies the
  work under the load that causes it.
