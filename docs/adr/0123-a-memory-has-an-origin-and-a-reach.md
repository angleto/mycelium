# ADR-0123: A memory has an origin and a reach

Status: Accepted (2026-12-15, by Angelo; task 56077e57, project mycelium, branch
memory-reach; analysis in the hub's note fb5c6199). Amended 2026-12-25: a merge keeps the text it
replaces (item 9, task 5e0b8329). Amends
[ADR-0114](0114-a-project-filter-admits-the-projects-members.md): a project
filter admits the project's members and, beyond them, every memory whose reach
is the workspace. Relates to: [ADR-0101](0101-a-workspace-can-be-marked-personal.md)
(the workspace is the reading boundary), [ADR-0049](0049-working-memory-delegated-to-the-caller.md)
(durable agent memory lives in the hub).

This record decides that a memory keeps the one project it comes from, its
origin, and gains a reach: how far it is recalled from. It decides what a search
that names no project means, how a memory is widened, and how a write that
repeats an existing memory is told apart from a new one.

## Context

Measured in production on 2026-12-15. A decision about the formal work of two
projects was recorded by an agent in one of them; a session in the other could
not recall it and wrote a second copy. Asked for that decision:

- `memory_search` with no project returned neither copy: with no project it
  searched only the blobs written in no project;
- `memory_search` with a project returned only that project's members, so a
  memory of another project was unreachable by design;
- the unified `search` with no project searched every project (`task_search`
  passes `ANY_PROJECT`), and returned one of the two copies.

So "no project" meant two different things in one system, and a lesson written
in one project reached a project created later only by being copied. Two copies
diverge, and nothing joined them: the two found that day differed by a sentence.

## Decision

1. **A memory has one origin.** `memory_blobs.project_id` (or, at the NULL
   perimeter, the project tag) is the project the memory comes from and follows
   its source, as ADR-0114 decided. Nothing in this record moves it.
2. **A memory has a reach**, `memory_blobs.reach`, one of `project` and
   `workspace` (migration 0099, a check constraint; every existing row is
   `project`). `project`: recalled from its origin only, the reach of a fact
   about a project's state. `workspace`: recalled from every project of the
   workspace, the reach of a lesson, a decision of method, a design to reuse, a
   preference.
3. **Recall in project X** (`memory._project_pred`, still the one definition):
   the members of X, plus every memory with reach `workspace` from any project.
   Each hit names its origin (`origin_project` on REST and MCP, the label of
   `whoami`), from one service function.
4. **A memory search that names no project searches every project**, as the
   unified search does. The blobs written in no project are an explicit filter
   (`no_project`), which cannot be combined with a project. The service's
   `None` perimeter keeps its meaning for the internal callers that ask for it.
5. **A write on the agent channel states its reach** (`memory.reach_required`).
   Other channels default to `project`. The silent default is how the two
   copies were born, and the word costs one argument where the decision is made.
6. **Widening is an update, never a copy.** `memory.reach.set` (REST
   `POST /memory/reach`, MCP `memory_reach_set`, CLI `mycelium memory reach`,
   and a button on the web's memory page) changes the reach in place. The caller
   presents the reach it read; a changed one is refused with the current value
   (`memory.reach_changed`). Narrowing is the same operation. Member-level, not
   reserved to a person: it is an act on the memory, not a decision about work.
   A blob that indexes a task, a note part or a comment is not a memory and is
   refused (`memory.index_blob`): it follows its source, and widening it would
   serve a task's text to every project as if it were a lesson.
7. **Deduplication at write time looks across the whole workspace.** A
   single-chunk write through `memory_write` (REST and MCP) compares itself with
   its nearest memories anywhere in the workspace (same namespace and embedding
   model, free memories only: `memory.is_free_memory` leaves out the blobs that
   index a task, a note part or a comment, one predicate read by this search,
   by the merge of item 8 and by the change of reach). At cosine 0.98 or
   above it is the same memory, and it updates the existing one instead of
   inserting when both share an origin or either reaches the workspace: the
   newer text replaces the older, the reach becomes the wider of the two, the
   write's sources and non-project tags are added, the origin stays. The reply
   says so (`deduplicated`). A near-duplicate in another project where both are
   project facts is not merged, since the same sentence about two repositories
   is two facts, and the reply names it (`similar_elsewhere`) so the writer can
   widen it. Writes that look are serialised per workspace by a transaction
   advisory lock, so two overlapping copies cannot both miss each other.
8. **The copies written before this record are joined once**, by
   `scripts/memory_merge_duplicate.py` (`memory.merge_duplicate`), a data step of
   the deploy run per pair with a dry run first. The ids are arguments of that
   step, never constants of the repository. The pair is checked before
   anything is read or written, by the dry run as by the merge
   (`memory.lock_merge_pair`): one id named twice is refused
   (`memory.merge_same`), and so is a survivor or a copy that indexes a task, a
   note part or a comment (`memory.index_blob`), since deleting it would
   unindex its source and the survivor would take the source and be erased
   with it.
9. **What a merge replaces is kept, signed and dated** (2026-12-25, migration
   0138). A sentence corrected in one value sits just above the threshold (the
   first class of the table below), so a contradiction written as the same
   sentence merges in silence, and the memory used to say the new text under
   the first writer's name, with the old one nowhere. Now each merge files the
   text it replaces with who wrote it, in which working session, with which
   model, when, how close the new one was and what the memory cited; the memory
   says who wrote the text it has, while `created_by` goes on saying who began
   it; and the reply names the writer and the date of the text replaced.
   `memory.history` (REST `GET /memory/{id}/history`, MCP `memory_history`, CLI
   `mycelium memory history`) reads every text, or the one of a given moment.
   A replaced text goes with its memory, with the person who wrote it, and with
   any one of the sources the memory cited then: which of them the text came
   from is not recorded, and nobody recalls it any more, so the doubt is
   settled by erasing. Texts merged before are gone; those memories say only
   when their text was written, from the activity log.

## Consequences

- The threshold 0.98 is measured, and the measurement is rerun by one
  command: `scripts/measure_dedup_threshold.py docs-history --rev 85c1274c`
  (read-only; bge-m3 at checkpoint 5617a9f6; run on 2026-12-16). It pairs
  paragraphs of this repository's decision records across every revision git
  holds, a public sample, in four classes, at most 300 pairs each and none
  longer than 4 000 characters:

  | class | must | pairs | median | max | at or above 0.97 | at or above 0.98 |
  |---|---|---|---|---|---|---|
  | paragraph edited by one sentence | merge | 114 | 0.9853 | 0.9996 | 76 | 67 |
  | paragraph revised by two sentences or more | (not decided) | 118 | 0.9736 | 0.9946 | 63 | 44 |
  | paragraph against its section | stay two | 300 | 0.7645 | 0.9631 | 0 | 0 |
  | two neighbouring paragraphs | stay two | 300 | 0.6122 | 0.8418 | 0 | 0 |

  The highest pair of distinct memories is a paragraph of ADR-0083 against
  its section 2 (0.9631), then ADR-0119 section 7 (0.9605). 0.98 keeps a
  margin of 0.017 above it and merges 67 of the 114 edits; 0.97 would merge 9
  more with a margin of 0.007. A wrong merge replaces a text and a missed one
  leaves a second row, so the threshold keeps the wider margin.
  The figures this record cited before (122 production memories, 7 381
  pairs, five pairs above 0.99) are withdrawn: the selection, the query and
  the pairs were never recorded, and the count did not add up (24 + 97 is
  121), so nobody could rerun them.
- Cost of the predicate, measured on the 20 000-blob workspace of ADR-0114
  (`core/tests/verify_ba568e20_perf`, the same seed on a throwaway database,
  on 2026-12-15), exact lexical branch, median of three runs each, ADR-0114's
  predicate against this one: with no workspace memory, 4.7 ms against 4.9 ms
  for the project with scalar members and 11.5 ms against 12.1 ms for the
  project with tag members; with 1 000 of the 20 000 at reach `workspace`,
  5.3 ms against 6.3 ms and 15.5 ms against 15.5 ms. The spread between runs
  of one predicate (up to 2 ms) is as large as the difference, so the reach
  arm costs at most about a millisecond here; the third arm is a bitmap scan
  of `ix_memory_blobs_reach_workspace`, whose cost grows with the workspace's
  memories at that reach, not with the workspace.
- A project filter now returns memories of other projects. That is the point
  for lessons, and it is why a state fact must stay `project`: the reach is the
  writer's statement that a memory holds everywhere, not the ranking's guess.
- `memory_write` on the agent channel without `reach` is refused. Callers that
  wrote there without it (the in-process agent runtime) now pass `project`.
- With `X-Project-Id` armed on a REST request, the row-level security policy
  of `memory_blobs` still admits only the armed project's scalar members, so it
  hides workspace memories of other projects exactly as it hides task blobs.
  That is the open defect of task 116e6167; its fix covers both.

## Alternatives rejected

- **A memory in several projects.** A project created later does not exist when
  the lesson is written, so every past lesson would need adding to it by hand,
  and the origin rule of ADR-0114 would break.
- **One copy per project**, the behaviour observed: copies diverge and none is
  authoritative.
- **Every project always, the current one ranked first.** Ranking orders by
  similarity, not by validity: a fact true only in one project reaches the
  others as if it held there. Kept as the explicit search with no project, not
  as the default of a project's recall.
- **A hierarchy of scopes** (workspace, area, project) with memories written at
  the level they hold. A memory written at the workspace level loses its
  origin, and an area level is a new concept where domain tags already narrow a
  search.
- **Deduplication within the origin project only**: it misses exactly the copy
  written from another project, which is the case measured.
- **Keeping the older text on a merge**: a near-duplicate is most often the
  same memory restated with a correction, and keeping the older wording drops
  the correction.

## Limits

- Reach across workspaces (a person's personal workspace and a shared one) is
  not decided here: the workspace is the reading boundary (ADR-0101). A reach
  that follows a person across their workspaces would be its own decision.
- Deduplication compares the local embedding tier only and only single-chunk
  writes; a long text split into chunks is written as before.
- The threshold is read from decision-record prose, not from memories. The
  population it acts on is measured by the same script's `db` mode: every
  free memory with a stored embedding, paired within one workspace and
  namespace, in a READ ONLY transaction, printing ids and similarities and
  never a text. Run in production on 2026-12-16 (image 2.6.12, the predicate
  inlined): 48 free memories in one workspace, 497 pairs within a namespace,
  one pair at or above 0.9, the twin pair this record opens with, at 0.9923.
  Production agrees with 0.98, the twin merges and nothing else reaches 0.9,
  but 497 pairs cannot bound a rate of wrong merges, so the threshold still
  rests on the public sample. The `db` mode is rerun when free memories pass
  500 or after the first reported wrong merge, and a distinct pair it finds at
  or above 0.98 reopens the threshold. Its escapes, a merge that should not
  have happened or a copy that should have merged, are the other evidence.
- A paragraph revised by two sentences or more overlaps an edit (44 of 118 at
  or above 0.98): whether a rewrite of one memory merges is not something a
  similarity threshold decides. A merge keeps the newer text, which is the
  right outcome for a revision; the case the threshold must refuse, two
  distinct memories, sits below 0.97 in the sample.