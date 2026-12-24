# ADR-0092: An inbound connector tags what it creates, once, with tags a person made

Status: Accepted (2026-12-04; Angelo approved the design in note 556f1c92 for
the Plaud recordings: exactly one of `call`, `meeting`, `memo`, plus `inbox`
while a decision is pending, and no provenance tag)
Relates to: ADR-0086 (inbound connectors), ADR-0091 (the same connector over
OAuth), ADR-0003 and ADR-0050 (project and client are structural, generic tags
are not).

Note (2026-12-22): where this record calls a note with no project
personal, it means a note filed in no project. It is not private: the
reading boundary is the workspace, and every member of the workspace,
guests included, reads the note
([ADR-0101](0101-a-workspace-can-be-marked-personal.md)). The text below
is kept as decided.

This record decides that a connector carries two lists of generic tags, one
for every item it creates and one added when the delivery named no project,
and that a delivery may name generic tags of its own. All of them are applied
when the note or task is created and never again.

## Context

ADR-0086 lets a connector say where an item lands, through a default project,
and nothing about what it is. A recorder sends calls, meetings and memos
through one connector, and what a person wants from the inbox is to see the
items nobody placed yet and to know which kind each one is. The tags that say
both already exist in Mycelium as generic tags; the connector had no way to
put them on.

## Decision

1. **Two lists on the connector, generic tags only.** `default_tag_ids` go on
   every note and task the connector creates. `unplaced_tag_ids` are added
   when the delivery names no project, whether the item then falls into the
   connector's default project or into none: "unplaced" is what the sender
   said, and the fallback project is exactly where an unplaced item waits. A
   project or a client tag is refused in either list: each has its own field,
   and here it would place items without the project rule of ADR-0003.
2. **A delivery may name tags**, `tags: ["call"]`, by name, generic tags that
   already exist in the workspace. An unknown name is a 422 that names it. The
   connector does not create vocabulary: an automation's typo would grow a
   tag nobody reviews. Names are resolved on every delivery, not only on the
   first: a wrong name is the sender's mistake whatever the reference's state.
3. **Applied at creation only.** A re-delivery of the same reference adds and
   removes no tag, and `tags` is not in the payload digest, so a re-delivery
   that differs only in its tags replays the first answer. Removing `inbox` is
   how a person says an item was triaged; a re-delivery putting it back would
   undo that whenever the source re-summarises. It is the rule the project
   already follows.
4. **Notes and tasks alike.**
5. **Stored as rows, not as an array.** `ingest_connector_tags (connector, role,
   tag)` with cascading foreign keys (migration 0049): a deleted tag leaves the
   lists instead of lingering as an id nobody can resolve. The lists are edited
   with the connector (`PATCH` with its version, a list replaced whole), in
   the settings screen and with the `tags` field of the Zapier app.

## Alternatives rejected

- **Tags also on updates, added but never removed.** It puts `inbox` back at
  every re-delivery, and a source that re-classifies would leave two kinds on
  one note.
- **Tags by id in the delivery.** A zap or a script reasons by name; names are
  unique per workspace and kind, so an id adds no guarantee.
- **Creating unknown tags on the fly.** See decision 2.
- **A server rule "no project means inbox" for every note.** A personal note
  without a project is legitimate (ADR-0021, ADR-0050); `inbox` is a choice of
  whoever configures the source.
- **`uuid[]` columns on the connector.** Nothing would remove a deleted tag's
  id from them.

## Consequences

- A Plaud zap sends `tags: ["call"]` (or `meeting`, `memo`) when it knows the
  kind; the connector adds `inbox` because the zap names no project.
- The Zapier app gains `tags`, and the `note_kind` field it lacked since
  ADR-0086 was amended to accept it (a recording is a `voice` note).

## What this does not cover

- Who decides whether a recording is a call, a meeting or a memo. The source
  does not say; it is a choice made when the zap is built (a classification
  step in the zap, or the person at triage).
- That an item carries exactly one kind is a convention of the person's, not
  a rule the server checks.
- Routing by content (ADR-0086 phase 2, decided in ADR-0107). "Unplaced"
  still means "fell into the fallback": a note the router moves out of it
  loses the connector's `unplaced` tags, one it keeps there keeps them.
