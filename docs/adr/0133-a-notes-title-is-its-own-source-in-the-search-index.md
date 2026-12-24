# ADR-0133: A note's title is its own source in the search index

Status: Accepted (2026-12-24, Angelo, on task c0fe1545). Relates to:
[ADR-0120](0120-a-comment-makes-its-task-or-note-findable.md) (a comment is its
own source, the shape followed here),
[ADR-0107](0107-an-inbound-connector-routes-by-content.md) (the router reads the
vectors of the parts).

This record decides how the title of a note enters the search index, how the
index follows it, and what a hit on it returns.

## Context

`notes.title` was in no blob: only the titles and bodies of the parts were
indexed. The search "Protocollo agente mycelium", which `whoami` tells every
agent to make, returned the note with that title at rank 10 (2026-12-23).

Two shapes were built or measured, by words only, on 169 notes of a real
workspace. Each cell is how many times the right note was in the first 3:

| search | not indexed | title in the first part | title as its own source |
|---|---|---|---|
| whole title (169) | 9 | 168 | 169 |
| first words of the title (169) | 35 | 120 | 118 |
| searches agents had made (20) | 1 | 3 | 3 |

## Decision

1. **The title of a note is one source, with one blob.** Provenance
   `('note_title', note_id)`, bound by `note_title_index_pointer`, one row per
   note. A title is at most 300 characters and is not chunked.
2. **The blob is seen where the note is.** It carries the note's project, tags
   and `note` channel, and the note's move and tag sync reach it. A note that
   is soft-deleted or held at the review gate withholds it at search time. A
   note at `index_scope='none'` has none. A hard delete erases it by provenance.
3. **The index follows the note's row, under that row's lock.** The resync locks
   the note before it reads the title. A rename holds that lock already, and a
   move, an erasure and a purge take it first.
4. **A hit resolves to the note and takes no row of its own.** The unified search
   keeps one row per note. When the title won it, the best part or annotation
   that also matched gives `part_id` and the snippet; when none did, `part_id`
   is null.
5. **Titles written before this are indexed by the worker**, the fourth pass of
   the note-search backfill, one note per transaction.

## Consequences

- A note with a title and no text is found.
- The vectors of the parts do not change, so the thresholds of ADR-0107 stand.
- Words of the title and words of the body are in different blobs. A query that
  mixes them matches neither blob on all its words; whether the note is still
  found then depends on the other branches.
- `memory_search`, which is not grouped by note, can return a note's title and
  one of its parts as two rows. It cannot return the title more than once.

## Alternatives rejected

- **The title inside the text of the note's first part.** Built and sent back
  twice. That text depended on two rows, `notes` and `note_part`, and on which
  part was first, so a rename, an edit, a reorder, a merge, a move and a restore
  all had to exclude each other. With a lock per part, titles went stale; with a
  lock per note, the writers that did not take it deadlocked or left another
  note's title on a merged part.
- **The title on every part.** One title would then fill a list that is not
  grouped by note.
