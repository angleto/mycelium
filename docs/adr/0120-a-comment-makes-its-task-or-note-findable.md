# ADR-0120: A comment makes its task or its note findable, and takes no slot of its own

Status: Accepted (2026-12-11, Angelo, answer to escalation f132ea4d on task
5b1d64f0: the default is decided there, acceptance is measured from the web,
and splitting long task text moves to task 4c0e2009). Mechanics written
2026-12-13. Relates to: [ADR-0077](0077-one-way-to-connect-two-things.md)
(its Open question on tasks in the memory walk), [ADR-0067](0067-an-instruction-is-a-comment-assigned-to-an-agent.md)
(an instruction is a comment), [ADR-0114](0114-a-project-filter-admits-the-projects-members.md)
(a blob is in a project by its tag).

This record decides how a sentence written in a comment on a task, or in an
annotation on a note, finds the task or the note it was written on: what is
indexed, how a hit is resolved and ranked, how the index follows the
comment's life, and what it does not cover.

## Context

Measured on 2.6 at b2c57122, 2026-12-13, and on 2026-11-26 and 2026-12-11
for the task:

| what | measured |
|---|---|
| sources in the search index | `task`, `note_part` and `note` (`blob_sources.source_kind`) |
| a task's blob | title, description and checklist (`task_search.render_task_for_search`) |
| comments and note annotations | not indexed |
| search for two exact sentences from comments of task abe8e936 | the task was not in the top 5 either time |
| comment text against description text | about 0.09x on the 60 most recent tasks, about 2.25x on 30 tasks of September and October, 22 of them with a long work diary |
| what the web asks for | `/search?kinds=task` from the task list (`TasksRoute.tsx`), tasks and notes from the command palette |
| what the task list shows of the answer | only the tasks that ALSO hold the typed word in title, description, checklist or a tag name: the server's hits were ANDed with the client's substring filter, so a task found by meaning never showed either |

The last row is what decides the shape. Indexing comments behind a `kinds`
value of their own would leave the complaint ("non funziona la ricerca per
commento, non si trova mai niente") exactly where it is, because no surface
the person uses would ask for it.

## Decision

1. **A comment is part of what makes its task findable, and an annotation is
   part of what makes its note part findable.** Every annotation is indexed:
   a comment, a suggestion (its body and the text it proposes), a reply, and
   an instruction, which is a comment ([ADR-0067](0067-an-instruction-is-a-comment-assigned-to-an-agent.md)).
2. **A comment is its own source in the index, not text appended to its
   parent's.** Each annotation has a set of blobs, chunked like a note part
   (the same chunker and the same embedding budget), recorded in
   `comment_index_pointer` with the task, or the note and part, it belongs to.
   The provenance is `('comment', id)`.
3. **A comment hit resolves to its task, or to its note part, and takes that
   slot.** The task branch and the note branch of the unified search retrieve
   the comment blobs along with the task and part blobs, on the same channel,
   and collapse them to one row per task and one per note. The best-ranked
   blob of the task wins the row. When it is a comment, the comment is the
   snippet and its id rides on the hit (`comment_id`). The kinds a caller
   sends do not change: a search for tasks or notes finds them through their
   comments.
4. **A comment never takes a slot of its own.** A task with forty comments is
   one row, so comments cannot push notes or other tasks out of a page by
   volume. That was the risk task e4fb00e3 was going to measure, and the rule
   removes it by construction rather than by a weight.
5. **The comment blobs inherit everything that decides where their parent is
   seen.** A task comment's blobs carry the task's tags and the `task`
   channel, with no project scalar, like the task's blob; a note annotation's
   carry the note's project, the note's tags and the `note` channel. They move
   with the parent: the tag sync of a task or a note covers its comments'
   blobs, and a note's rescope covers them too. A parent at
   `index_scope='none'` has no comment indexed.
6. **Visibility is decided at search time, as for notes.** A soft-deleted
   comment, a comment on a soft-deleted task, and an annotation on a note that
   is soft-deleted or held at the review gate keep their blobs and are
   withheld by the effective-source predicate, in the one place where that
   predicate lives; a restore needs no re-index. A hard delete of the comment,
   of its task or of its note erases the blobs by provenance.
7. **The index follows the comment's writes from one point.** Every mutation
   of an annotation writes a revision through `annotations._log_annotation_revision`,
   which marks the comment for re-index; mapper listeners cover the ORM
   insert and delete. The flush runs in `db.tenant_session` before commit,
   after the task and note indexes, so a comment is searchable exactly when
   it has committed.
8. **Comments written before this are indexed by a job, not at startup**
   (`comment_search.run_backfill`, run as the third pass of the note-search
   backfill worker), one comment per transaction, sharing that worker's
   ceiling per tick.
9. **The task list lets the server decide the free text.** A task passes when
   the client's own substring filter matches it, as before, or when the
   server found it and it satisfies the query's structured atoms
   (`state:`, `@tag`, `due:` and the rest). This is what the list's code
   already said it did; the substring match is kept beside the server's hits
   because a tag name is matched there and is not in the index.
10. **The web shows the comment that found the row.** In the list, on the
    board and in the palette, a task a comment won carries that comment's
    snippet under its title, the matched words highlighted; in the palette a
    note an annotation won carries the annotation's. The snippet is a
    `ts_headline` of the comment as written, not escaped HTML, so the web
    splits out the match markers and renders the rest as text, never as
    markup. A task found by its own text shows nothing extra.

## Consequences

- The person finds a task from a sentence of its work diary, in the task
  search box and in the command palette, and a note from an annotation in
  the palette, and sees the sentence under the row (decisions 9 and 10).
- REST and MCP `search` return the hit under the task or note kind, with
  `comment_id` when a comment won the row.
- The index grows by one blob set per annotation. On the September and
  October tasks, where comments are about 2.25 times the description, that is
  the bulk of the task index.
- Ranking quality with comments in is not measured here. Task e4fb00e3
  measures it (recall@k and MRR with distractor status comments) and revises
  this default with its numbers if they show harm.

## Alternatives rejected

- **Comments appended to the task's blob.** One blob per task, no new source,
  maintenance for free. Rejected: the task blob is not chunked (that is task
  4c0e2009), so a work diary of 2.25 times the description would reach the
  embedder's window and its tail would be semantically invisible; the hit
  could not say which comment matched; and every comment would re-embed the
  whole task.
- **Comments as their own kind, with their own slots.** Rejected by the
  decision: the web would not ask for them, and if it did they would crowd
  out notes by volume.
- **Erasing a soft-deleted comment's blobs and re-indexing on restore.**
  Simpler on the comment, but a soft-deleted task or note still needs its
  comments withheld without erasing them, so the predicate leg is needed
  anyway, and two mechanisms for one rule is the divergence this avoids.

## What it does not cover

- Whether tasks enter the memory graph walk (ADR-0077 Open) is unchanged and
  stays with task e4fb00e3.
- A comment blob is also a memory blob: `memory_search` without a channel can
  return one as an opaque row, as it already returns a task's blob.
- The snippet is the comment's best fragment for the query (`ts_headline` over
  the winning chunk), not the whole comment.
