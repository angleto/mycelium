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

Then the choice was attacked with two designs that keep no copy of the title,
over the same notes with the production search, words and vectors together. The
vectors are of multilingual-e5-small, a stand-in for bge-m3. Each cell: right
note first / in the first 3 / mean reciprocal rank.

| search | not indexed | own source | title read at query time | title and text matched together at query time |
|---|---|---|---|---|
| whole title (60) | 19 / 29 / 0.419 | 55 / 60 / 0.958 | 52 / 58 / 0.918 | 55 / 60 / 0.958 |
| first words of the title (169) | 24 / 43 / 0.210 | 99 / 127 / 0.686 | 74 / 120 / 0.594 | 98 / 139 / 0.707 |
| words of the title and of the body (123) | 45 / 61 / 0.453 | 68 / 94 / 0.659 | 46 / 62 / 0.459 | 99 / 109 / 0.855 |
| words of the body only (60) | 47 / 53 / 0.839 | 47 / 53 / 0.839 | 47 / 53 / 0.839 | 47 / 53 / 0.839 |
| searches agents had made (20) | 8 / 10 / 0.474 | 8 / 9 / 0.477 | 8 / 10 / 0.474 | 9 / 10 / 0.499 |
| title paraphrased, no word shared (40) | 3 / 6 / 0.116 | 3 / 7 / 0.127 | 3 / 6 / 0.116 | 3 / 6 / 0.116 |

The 20 searches of agents are too few to separate the designs, and the title and
mixed searches are made from the notes, not taken from people. The vectors of
bge-m3 are not measured.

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
   move, an erasure and a purge take it first. So does a project that changes
   client, which re-tags its notes in one statement: a title being indexed for
   the first time has no blob yet for it to re-tag.
4. **Whoever takes many rows never holds some while it waits for others.** A
   title makes a save write two blobs of a note, up to 2 s of embedding apart,
   under the lock of the note, so an order that differs between two writers is
   now a deadlock where it was not.
   - Tasks and notes: a purge, the emptying of the bin and a change of client
     take their whole set or none of it (`row_locks.hold_all`), and wait for a
     busy row with empty hands. No order is asked of the others: an agent's
     turn writes tasks and notes in the order it reads them.
   - Blobs: whoever writes several takes them first, all at once, in id order
     (`blob_locks`): the commit, for all it will index; a consolidation; an
     erasure.
   - What can be done later waits for nobody and skips what is locked: the
     access counter, written after the call has committed; the tier decay; the
     embedding sweep; the retention sweep. An access to a blob being written
     is not counted.
5. **A title is the note's text wherever a provenance is read.** What a model
   wrote after reading a title, and a memory made from one, name the note, as
   for a part. One function answers which notes a provenance names
   (`note_lineage.notes_named_by`), so a new kind is added in one place. A
   title that is cleared takes its own blob away and leaves the citations: the
   memory made from it still holds its words, and is withheld with the note.
6. **A hit resolves to the note and takes no row of its own.** The unified search
   keeps one row per note. When the title won it, the best part or annotation
   that also matched gives `part_id` and the snippet; when none did, `part_id`
   is null.
7. **Titles written before this are indexed by the worker**, the fourth pass of
   the note-search backfill, one note per transaction.

## Consequences

- A note with a title and no text is found.
- The vectors of the parts do not change, so the thresholds of ADR-0107 stand.
- Words of the title and words of the body are in different blobs, so a query
  that mixes them matches neither on all its words. It is found more often than
  before, and less often than if the two were matched together (table above).
  Letting the words of a query lie in different sources of one note is a change
  to the word search, not to this index (task a3487473).
- The count of a search's accesses is one short transaction more, on the
  connection the call holds. A call that fails counts nothing, as before.
- A rename clears the hosted vector of the title, which the embedding sweep
  writes again. For the text of a part it still stays that of the old text, as
  before this record.
- A facet attached to a note reaches the blob of its title at the next rename, as
  it reaches a part's at the next edit.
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
- **The title read at query time, in no index.** No copy to keep, no migration.
  It is worse on whole titles, first words and mixed searches, and a note with
  no text is still not found.
- **Title and text matched together at query time.** Best on mixed searches. No
  index can serve it: on 5,070 notes it took from 417 ms to 1.3 s on common
  words, against 1 to 72 ms for the present search (loaded machine).
