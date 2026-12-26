# ADR-0135: What a memory was served and used for is a register, not a counter

Status: Proposed (2026-12-25). The register in place of the counter, and the
citation as the sign of use, were approved by Angelo on 2026-12-17 (task
23608528). Amends [ADR-0016](0016-memory-human-tiering-and-rag-alignment.md)
(the tier is withdrawn), [ADR-0096](0096-a-reference-is-written-with-an-at-sign.md) (a
memory can be cited) and [ADR-0048](0048-fuel-table-retention.md) (one more
table is pruned).

This record decides what is written when a memory is given to a reader, what
counts as a use of it, and what becomes of the access counter and of the tier
computed from it.

## Context

Every search added one to `access_count` and `access_score` of each blob it
returned and set its `last_accessed_at`. The numbers said that a blob had been
returned, not to whom, for what, in which place, nor whether it served. Nothing
could answer the question they were kept for: is a recalled memory of use?

What read them, on 2.7: the tier job, the answers that showed `tier` and
`access_count`, and one line of the memory page. The tier (hot, warm, cold) was
read by no search, no ranking and no storage choice: it was computed to be
shown. The deadlock between two searches that counted the same blobs in
opposite orders was already gone on 2.7, where the count was one statement
after the commit that skipped locked rows.

Opening a memory by its id is a poor sign of use: a recall gives the text, and
an agent uses it without opening anything.

## Decision

1. **`memory_exposure` holds one row for each thing that happened to one
   memory.** `served`: a recall gave it, with the call, its rank, the surface
   and the probability it had of being given. `opened`: somebody asked for it
   by its id, a weak sign. `cited`: a text names it, the sign of use, once for
   each text. Each row has the working session, the task and the hold, where
   there are. Identifiers, numbers and instants: never a text.
2. **Whoever gives the memories writes the rows, not the search.** A search
   finds more than a page shows, and a context cut to its budget gives fewer
   than it asked for. The functions that recall are found by reading the code
   from the one door of the retrieval pipeline, and a test refuses one that
   neither writes nor is listed with the reason it gives nothing.
3. **Only memories.** The blobs that index a task, a note or a comment are
   replaced at every edit of their source, and a row on one would go with the
   edit. They keep their place in the ranks and get no row.
4. **A recall does not depend on the register.** Its rows are written after the
   call has committed, in a transaction of their own, which waits at most 200 ms
   for a lock and 2 s for a statement. What fails is logged and lost. A memory
   being erased is skipped. A citation is written with the text that makes it,
   in its transaction: that is a write already.
5. **A memory is cited like a task or a note**: `@` and the first eight digits
   of its id, or `@memory:` and the digits. An untyped code that also names a
   task or a note is ambiguous and is not guessed; in backticks it is code. The
   list of memories a handoff rests on is a citation as well. The MCP tools that
   take a memory's id take its first digits.
6. **A session says who it is when it recalls.** The recall tools take
   `worker_id` as the writing tools do, because one credential serves several
   sessions. The task is the one the recall was for, or the one the session
   holds: a session that holds two is not guessed.
7. **The probability is 1.** Nothing is drawn at random. The column is there
   because a replay divides by it, and a row written without it could not be
   used later.
8. **The counter, the score, the last access and the tier are removed**, with
   the job, the route and the tool that computed it. A count is a query on the
   register. The old counts are not converted: they do not say when, to whom or
   in what order. The four columns stay in the table for one release, unread:
   the version before this names them in every statement on a memory, and it
   serves on the new schema until its last pod is replaced, and again after a
   return to its image.
9. **It is personal data.** A row says what a session, and so a person, was
   given and when. It is kept `memory_exposure_retention_days` (180), deleted by
   the job that prunes the other telemetry. It goes with the memory, and loses
   the session when the session goes with the person who opened it. Every member
   of the workspace reads it, as they read the memories, and nobody else.

## Consequences

- When two memories are merged the rows of the one deleted go with it.
- A row is dated when its transaction began, so a reader that keeps up with the
  register by its cursor leaves the last minute for the next round.
- The 180 days are a choice, not a measure: two quarters of tasks to replay.
- Nothing forgets a memory because of what the register says. A memory never
  cited is at most a candidate for a review.

## Rejected

- *Rows written by the retrieval pipeline.* One place instead of ten, and it
  would record what was found, not what was given.
- *Rows written in the transaction of the recall.* A read would fail, or wait,
  because of its own record.
- *Keep the counter as a column fed by the register.* Two answers to one
  question, and a write on the row at every read again.
- *Record the index blobs too.* Their ids do not last.
- *Count the opening as the use.* See the context.
