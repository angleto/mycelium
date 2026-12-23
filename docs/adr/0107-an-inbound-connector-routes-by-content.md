# ADR-0107: An inbound connector routes what it delivers by content, into projects it allows

Status: Proposed (2026-12-08; task e78478c3, design in note 912701aa, branch
2.6; migration 0066).
Relates to: [ADR-0086](0086-an-external-system-delivers-through-a-connector.md)
(inbound connectors; this is its phase 2),
[ADR-0092](0092-an-inbound-connector-tags-what-it-creates.md) (the `unplaced`
tags, which a routed note loses), ADR-0032 (the garden classifier, which
proposes generic tags and never a project), ADR-0003 and ADR-0050 (the project
is structural).

## Context

A recorder delivers through a connector with no project: the sender does not
know what a recording is about. Every recording lands in the connector's
default project, and a person moves it by hand (notes 949d00a5 and b4e0215b
were moved that way). Mycelium already holds, for every note, the vectors the
search index computed, and already knows which project each note is in: the
two together are a classifier with no new model.

## Decision

1. **Off by default, per connector.** `ingest_connectors.routing_enabled`,
   edited with the connector under Settings, Connections. A delivery that
   names a project is never routed.
2. **Only into allowed projects.** `ingest_connector_route_projects` lists
   the projects a connector may move a note into: active projects only, at
   most 50, a deleted project leaves the list by cascade, and an archived one
   is skipped by the router without anybody editing the list. Both keys of
   the table are composite with `org_id` (`(project_tag_id, org_id)` to
   `tags`, `(connector_id, org_id)` to `ingest_connectors`), so the database
   itself refuses a project of another workspace, whoever writes the row. A
   confident match outside the list stays in the fallback,
   `kept`/`not_allowed`, with the suggestion recorded. An empty list moves
   nothing.
3. **Asynchronous and idempotent.** The delivery (push) or the sync (pull)
   queues the item in the transaction that creates the note
   (`ingest_items.routing_state = pending`, `routing_due_at`); the worker
   scores the note later in a transaction that locks nothing, then decides
   in one that locks the note and then the item (`FOR UPDATE SKIP LOCKED`),
   and records the decision in the same transaction as the move. A path that
   moves, erases or purges a note takes the note's row lock first: a move
   (which then re-scopes the note's search blobs), the router (the note, then
   the item, then the move), the erasure and the purge (the note, then its
   blobs, then the row). The router used to hold the item while it scored and
   then ask for the note, and the erasure used to delete the blobs before it
   reached the note: either way an erasure started meanwhile deadlocked with
   the router, and Postgres cancelled the erasure a person had asked for. The
   re-delivery of a reference still locks the item before it writes the note
   (task 0ece0fc0); the router takes the item `SKIP LOCKED` so it never waits
   on one. A decided item is never queued again: a re-delivery of the same
   reference, unchanged or changed, leaves it as it is. A pulled recording whose summary or transcript has not
   arrived yet waits for it (at most 30 minutes per look) instead of being
   decided on its header. Whatever a decision raises, a domain refusal or a
   database error such as a statement timeout, rolls back that item alone:
   it is deferred and counted (`kept`/`failed` after 6 attempts), and the
   pass goes on to the items behind it.
4. **The classifier.** A note's vector is the normalised mean of the vectors
   of the first chunk of each of its parts, read from `memory_blobs`; a
   project's centroid is the mean over its notes; the score is the cosine.
   A project needs 3 notes to be a candidate. Only vectors of a model with a
   calibration (`ingest_routing.CALIBRATIONS`, today `BAAI/bge-m3`) are read,
   for the note and for the centroids alike: the thresholds are cosines on
   one model and mean nothing on another's. A note with no such vector is
   retried, then `kept` with reason `no_embedding`. The decision records the
   calibration's version, which names the model
   (`centroid-head1-v2:BAAI/bge-m3`).
5. **Which notes are labels.** A note a routing connector delivered counts
   towards a centroid only while the latest recorded move of it was a
   person's and it is still where that person put it. A note the router
   routed and nobody moved, one waiting in the fallback, and one an agent
   moved do not count, so the router learns neither from itself nor from
   another model. Every other note counts.
6. **The rule.** Moved (`routed`/`confident`) when the best project scores
   at least 0.73, leads the second by at least 0.03, is not the fallback,
   and is allowed. Otherwise `kept`, with reason `below_threshold`,
   `fallback_best`, `not_allowed` or `no_candidates`. A routed note loses the
   connector's `unplaced` tags (ADR-0092): it is placed.
7. **A person who moves first wins.** The router's move is conditional on the
   note still being in the fallback, checked under the note's row lock
   (`notes.move_if_in`); every move of a note takes that lock. A move of the
   note recorded while the item is pending (point 9) settles it too, wherever
   the move left the note: a person who moves it away and back into the
   fallback has placed it there. Either way the decision is
   `skipped`/`placed_by_person`, and nothing is overwritten.
8. **Recorded and visible.** The item carries state, reason, score, margin,
   model, suggested and fallback project, and the time of the decision. The
   suggested and the fallback project are keyed on `(id, org_id)` too, so a
   decision cannot name a project of another workspace, and a project
   deleted later leaves the decision without it (`SET NULL` of the project
   column alone). The model is the calibration's version, which carries the
   embedding model's id, so it is `text`, and so is
   `classification_feedback.model_version`, which a later move copies it
   into. The decision is audited on the item, and the note shows it
   (`NoteOut.ingest_routing`) with one button: back to the fallback for a
   routed note, to the suggestion for a kept one.
9. **Every move is the feedback.** A move of a note a routing connector
   delivered, by anyone but that connector and the system, writes
   `classification_feedback` with `suggestion_type = 'project'`: `reject` (a
   routed note moved to the fallback), `accept` (a note moved to the
   project the router suggested, routed or kept), `override` (anywhere else,
   and any move before the decision), with the model version, the scores and
   the caller's class. The rows are what point 5 reads.
10. **Erasure.** A note that is deleted, or erased so that the item is a
    tombstone with `note_id` NULL, is `skipped`/`target_gone` and never moved.

## The measurement

`scripts/eval_ingest_routing.py` measures the classifier with the router's
own pieces (the indexer's chunker, the head chunk, `decide`), and a test
asserts that its cosines are the router's on the same vectors. The corpus is
one workspace exported on 2026-12-08: 273 notes, 217 in a project. The
vectors were not read from production (no read-only access was available to
the measuring session); they were computed with the production model,
`BAAI/bge-m3`, at the production window of 2048 tokens, on the chunks the
indexer cuts, which is how the index computes them. Each labelled note is
left out in turn and decided against the others, the truth being the project
it is in; the recorder's fallback project is the fallback, and every project
is allowed.

| | value | 95% Wilson interval |
|---|---|---|
| top-1 accuracy, labelled notes | 163/217 = 0.751 | 0.690 to 0.804 |
| moves at 0.73 and 0.03 (coverage) | 104/217 = 0.48 | |
| right among those moves (precision) | 99/104 = 0.952 | 0.892 to 0.979 |
| thresholds chosen on half the notes for 0.95, measured on the other half, 20 splits each way | precision 0.916 at coverage 0.41 | 0.79 to 0.97 at one half's size |
| the same for 0.90 | precision 0.877 at coverage 0.62 | 0.78 to 0.94 at one half's size |

The pair 0.73 and 0.03 is the one the sweep chooses for 0.95 on the whole
set, and the median of the choices made on halves. Out of sample the
precision is lower than in sample, and no pair certifies 0.90 at the lower
bound of the interval: the set is too small for that.

The recordings are 9 notes with a project. At these thresholds 5 of them
are moved and 2 of the 5 are wrong, both between two closely related client
projects. Note 949d00a5 (truth: the anti-phishing project) is best matched
with the fallback by a margin of 0.011 and stays there. Note b4e0215b (truth:
a client's technology project) scores 0.846 for the anti-phishing project with
a lead of 0.084, well above both thresholds: with both projects allowed, it
would be moved into the wrong one. No threshold keeps it out without giving
up most of the coverage.

**The precision does not hold for recordings**, which are what a recorder
connector delivers. Routing therefore stays off by default, and a connector
should be switched on only with an allowed list that leaves out one of two
projects it confuses. The feedback of point 9 is the set the next
measurement reads.

An earlier measurement truncated every chunk at 512 tokens, while 490 of the
657 head chunks are longer (median 692 tokens); it reported 0.955 at 0.72 and
0.035. At 2048 tokens the same thresholds give 97/103 = 0.942, which is why
they were measured again.

**To be measured again (2026-12-23, task c0fe1545).** Since that date the note's
title is indexed with its first part, so the head chunk of a note whose text
does not already open with its title has a different vector from the one these
figures were taken on. The effect on the thresholds has not been measured. The
script composes the text the same way, so running it again measures it.

Not measured: a language model through the gateway. It would send transcripts
to a third party, and the measurement above does not show that it is needed
before the feedback says so.

## Consequences

- A recorder connector can be switched on with the projects it may fill; the
  feedback says whether the thresholds hold on recordings.
- `classification_feedback.suggestion_type` admits `project`, with an index
  on the latest move of a note; garden_apply's own set is unchanged.
  `classification_feedback.model_version` is `text`: a version longer than
  64 characters given to garden_apply, which the column refused, is stored.
- `tags` and `ingest_connectors` carry `UNIQUE (id, org_id)`, the target of
  the composite keys; it is implied by each primary key and refuses nothing.
- Every move of a note locks the note's row, so two moves of one note are
  serialised.
- The worker runs one more loop (`ingest_routing`, every 30 seconds, 20 items
  per pass).

## Alternatives rejected

- **Routing in the delivery request.** It would put the classifier's latency
  and failures on the sender, and a pulled recording is not complete when
  first seen.
- **The garden classifier (ADR-0032).** It proposes generic tags by
  co-occurrence and never a project: coverage zero for this question.
- **Routing into any project.** The connector acts for one person with the
  sender's trust; the allowed list is the person's statement of where that
  trust reaches.
- **Counting routed notes, or notes an agent placed, in the centroids.** A
  wrong move would make the next wrong move more likely.
- **A check of the workspace in the service only.** It holds for one caller;
  the composite key holds for every writer.
- **Thresholds chosen to keep b4e0215b out.** Fitting one note is not a
  measurement, and the coverage it costs leaves little to route.

## Limits

- Tasks are not routed: a task always lands in a project, and a move changes
  its workflow.
- A note is decided once: content that changes after the decision does not
  route it again.
- One threshold for every connector and workspace, measured on one workspace
  whose labels are taken as true.
- The vectors of the measurement were computed offline, not read from the
  index; a note the index embedded with another configuration, or did not
  embed within its deadline, is scored on what the index holds.
- Migration 0066 follows 0063 on this branch; it is re-pointed when 0064 and
  0065 land first.
