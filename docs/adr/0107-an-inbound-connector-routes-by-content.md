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
   the projects a connector may move a note into (projects only, at most 50,
   a deleted project leaves the list by cascade). A confident match outside
   the list stays in the fallback, `kept`/`not_allowed`, with the suggestion
   recorded. An empty list moves nothing.
3. **Asynchronous and idempotent.** The delivery (push) or the sync (pull)
   queues the item in the transaction that creates the note
   (`ingest_items.routing_state = pending`, `routing_due_at`); the worker
   decides it later, locking it `FOR UPDATE SKIP LOCKED`, and records the
   decision in the same transaction as the move. A decided item is never
   queued again: a re-delivery of the same reference, unchanged or changed,
   leaves it as it is. A pulled recording whose summary or transcript has not
   arrived yet waits for it (at most 30 minutes per look) instead of being
   decided on its header. A note with no vector yet is retried, then `kept`
   with reason `no_embedding`.
4. **The classifier.** A note's vector is the normalised mean of the vectors
   of the first chunk of each of its parts, read from `memory_blobs`; a
   project's centroid is the mean over its notes; the score is the cosine.
   A project needs 3 notes to be a candidate. A note the router routed and
   nobody moved since, or one still waiting in the fallback, does not count
   towards any centroid, so the router does not learn from itself. The model
   is recorded as `centroid-bge-m3-head1-v1`.
5. **The rule.** Moved (`routed`/`confident`) when the best project scores
   at least 0.72, leads the second by at least 0.035, is not the fallback,
   and is allowed. Otherwise `kept`, with reason `below_threshold`,
   `fallback_best`, `not_allowed` or `no_candidates`. A routed note loses the
   connector's `unplaced` tags (ADR-0092): it is placed.
6. **Recorded and visible.** The item carries state, reason, score, margin,
   model, suggested and fallback project, and the time of the decision; the
   decision is audited on the item, and the note shows it (`NoteOut.ingest_routing`)
   with one button: back to the fallback for a routed note, to the
   suggestion for a kept one.
7. **What a person does is the feedback.** A move of a routed or kept note
   by anyone but the system writes `classification_feedback` with
   `suggestion_type = 'project'`: `reject` (a routed note moved back),
   `accept` (a kept note moved to its suggestion), `override` (anywhere
   else), with the model version and the scores. A move while the item is
   still pending is not feedback: it is the person deciding first, and the
   router then skips the note (`skipped`/`placed_by_person`).
8. **Erasure.** A note that is deleted, or erased so that the item is a
   tombstone with `note_id` NULL, is `skipped`/`target_gone` and never moved.

## The measurement

On one workspace, 273 notes (217 in a project, 20 projects), each note left
out in turn and classified against the others, the truth being the project it
is in now. Vectors computed offline with the production model on the first
chunk of each part, truncated at 512 tokens.

| | value | 95% Wilson interval |
|---|---|---|
| top-1 accuracy, centroid, labelled notes | 159/217 = 0.733 | 0.670 to 0.787 |
| top-1 accuracy, 10 nearest notes | 144/217 = 0.664 | 0.598 to 0.723 |
| moves at the thresholds above (coverage) | 89/217 = 0.41 | 0.35 to 0.48 |
| right among those moves (precision) | 85/89 = 0.955 | 0.890 to 0.982 |
| precision, thresholds chosen on half and measured on the other half, 20 splits | 0.932 at coverage 0.40 | about 0.82 to 0.98 at one half's size |

Per-project recall is high for large projects (0.82 to 1.00 for the five with
15 or more notes) and zero by construction for projects with 3 notes or fewer.
The default project of a recorder is poorly recognised (recall 1 of 6), which
is the reason a note whose best match is the fallback stays there rather than
being moved into it.

No pair of thresholds reaches 0.90 at the lower bound of the interval with
useful coverage: the best in-sample point is 37 moves at 0.906, on a narrow
ridge that does not survive the split. The set is too small to certify the
target at 95% confidence; the point estimate does reach it out of sample. The
recordings themselves are 9 notes with a project: 4 of them would be moved at
these thresholds, and 2 of the 4 would be wrong, both between two closely
related client projects. That is too few to measure and enough to show where
the risk is. Hence: off by default, the allowed list (a person can leave one of
two confusable projects out), and the feedback in point 7, which is the set
the next measurement reads.

Not measured: a language model through the gateway. It would send transcripts
to a third party, and the measurement above does not show that it is needed
before the feedback says so.

## Consequences

- A recorder connector can be switched on with the projects it may fill; the
  first weeks of feedback say whether the thresholds hold on recordings.
- `classification_feedback.suggestion_type` admits `project`; garden_apply's
  own set is unchanged.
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
- **Counting routed notes in the centroids.** A wrong move would make the next
  wrong move more likely.

## Limits

- Tasks are not routed: a task always lands in a project, and a move changes
  its workflow.
- A note is decided once: content that changes after the decision does not
  route it again.
- One threshold for every connector and workspace, measured on one workspace.
- The measurement truncated the first chunk at 512 tokens where the index
  embeds up to 2048; the head of a long part is approximated.
- Migration 0066 follows 0063 on this branch; it is re-pointed when 0064 and
  0065 land first.
