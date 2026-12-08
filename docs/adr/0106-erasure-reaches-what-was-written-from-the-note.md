# ADR-0106: The erasure of a note reaches everything written from it

Status: Proposed (2026-12-07, corrected 2026-12-08 after the independent
verification of the first delivery; task ef7d062d, project mycelium, branch
2.6; migration 0065).
Relates to: [ADR-0005](0005-hierarchical-memory-pgvector-hybrid-rrf.md)
(erasure by provenance), [ADR-0039](0039-fungal-decomposition-pipeline.md)
(the distillation), [ADR-0041](0041-autonomous-retention-spares-originals.md)
(which it amends), [ADR-0043](0043-human-gated-review-state-for-ai-generated-nodes.md)
(`origin_model_id`), [ADR-0076](0076-an-agent-checks-and-revises-a-person-keeps-the-last-word.md)
(the revision), [ADR-0086](0086-an-external-system-delivers-through-a-connector.md) and
[ADR-0097](0097-a-connector-reads-a-source-through-an-adapter.md) (the connectors).

This record states who may erase a note and from which surface, what the
erasure deletes beyond the note, how the database keeps a generator, a
connector, a mailbox copy and the activity log from escaping it, and what it
still does not reach.

## Context

The independent verification of 2.6.3 measured it (eval scenario
`erasure_propagation`, 3 events out of 3): after `gdpr_erase_note` of a source,
the note distilled from it was still the first hit of the query that had found
the source. The erasure deleted the note's search blobs, its facts and its
turns. It did not read the lineage, and the lineage was only a `hypha_of` row
of `note_note_link`: a person's assertion, which anyone holding the link scope
may remove and which a person may draw between two notes nobody generated.

Measured while correcting it, each by putting the old behaviour back into the
new code and watching a test fail: a note in the bin, or a proposal at the
review gate, could not be erased at all (`NOTE_NOT_FOUND`); a blob citing the
note and another source survived the erasure with the note's text in it; the
parts a merge had moved out of the note into another note stayed in that note
and in its revisions; erased from a request scoped to another project, the
note's blobs kept its text, because the blob delete ran under the request's
perimeter; a recording pulled by a connector came back as a new note at the
next sync, because its reference had lost its note and read as never written;
the edit of a part logged the new body in the activity log, where no erasure
could reach it.

The independent verification of that first correction (revision 6e7f9c0e)
measured five more, each with a test that failed on it:

- a knowledge-graph extraction already reading a note that holds parts
  merged out of the erased note wrote, after the erasure, an entity named
  from the erased text: only the distillation held its sources, the
  extraction read with a plain SELECT;
- a memory blob citing that note (the *host*) kept the erased text: only
  blobs citing the erased notes or their parts were deleted;
- the redaction of the activity log took its ids from a `gdpr_erase` row the
  application could write itself, and matched them as substrings: a forged
  row naming a double quote redacted the whole workspace's log, and one
  naming a note purged from the bin redacted that note's rows;
- a note made from an email left the message in `email_messages`, a table of
  Mycelium, with subject and body, and the person could make the note again
  with one click;
- over the stdio MCP transport a model erased with the person's session token,
  which the server reads as the person.

## Decision

**1. The erasure is a person's act, made where a person acts.**
`gdpr_erase_note` refuses every caller that is not a person
(`agent.person_only`): an agent's credential, a person's words turned into
calls by a model, the CLI's token, the server acting on its own. The refusal
is in the service, so REST and any later surface share it; the scope maps
keep `memory:delete`, as for the other acts a service reserves to a person.
The MCP tool refuses on every transport, with the same code: over HTTP the
caller holds an agent token, and over stdio it holds the person's session
token while a model chooses the calls, and nothing on that session tells the
two apart (task 6568cd4d, the general correction). A person erases from the
web app or with `POST /notes/{id}/erase`. The closure reaches notes the
caller never named, and nothing undoes it.

**2. A generation is a recorded fact.** `note_derivation (source_note_id,
derived_note_id)` is written in the transaction that creates a note a model
wrote from other notes: a distillation, a pattern, a season, and a revision
(whose sources are the original's sources and the original itself, which the
reviser read). The application inserts and reads the rows and neither updates
nor deletes one; the rows go with either note through their foreign keys. A
pair across workspaces is refused by a trigger.

**3. A generator cannot forget it.** A note carrying `origin_model_id` with no
`note_derivation` row is refused when its transaction commits (deferred
constraint trigger `trg_notes_generated_have_a_source`). The trigger fires on
the insert and on a write of `origin_model_id`, so a generated note whose
source was later deleted for good stays editable.

**4. The erasure deletes the closure.** `services.note_erasure.gdpr_erase_note`
erases the note and what its content went into, followed until nothing new is
found:

- every note recorded as derived from a note of the closure, at any depth;
- every part merged out of a note of the closure into another note (the
  *host*), live or in the part bin, and every revision of the host that
  photographed one of those parts;
- everything generated from a host: its derived notes, its facts, and every
  memory blob that cites it. Nothing records whether a generation over the
  host came before or after the merge, so all of it goes and is generated
  again from what is left. The search blobs of the host's own parts stay:
  they mirror those parts, which stay;
- for every note of the closure: every memory blob that cites it or one of its
  parts, **whatever else the blob cites**, its facts, its attachments' bytes
  (in object storage too), its revisions, the classifier's cached suggestions
  and pending jobs, and every row its foreign keys cascade.

A note in the bin and a proposal at the gate are erased like any other. The
response lists what went by kind: notes (the one named first), parts, memory
blobs, attachments and facts by id, the hosts that lost parts, the connector
references and email messages turned into tombstones, and how many log rows
were redacted.

**5. A connector or a mailbox does not bring an erased note back.** The row of
the reference a connector delivered the note from (`ingest_items`) stays, as a
tombstone: no note, no payload fingerprint, no stored answer, no pull state,
`last_outcome = 'erased'`. A delivery of the same reference, with the same
payload or a changed one, and a pull sync that lists the recording again, find
the tombstone and write nothing, not even the fingerprint of what arrived. A
pull connector taking over a push connector binds an erased delivery to a
tombstone of its own, so the takeover does not write the recording as a new
note either. The copy of an email message a note was made from
(`email_messages`) is treated the same way: subject, body, snippet,
addresses and threading headers are emptied, `erased_at` is set, the blobs
ingested from the message and the replies a model drafted from it are
deleted, and the row stays with the account and the provider's message id,
so the next sync finds the message known and stores nothing. A tombstone is
not listed, not readable and cannot be made into a note or a task again.

**6. The activity log keeps no words of an erased note, and the application
cannot use the redaction for anything else.** The log stays append-only: the
application holds INSERT and SELECT on it and nothing else, and the trigger
refuses every DELETE and every UPDATE but one. Because the application can
write any row it likes, the ids to redact are not taken on its word. Before
deleting anything the erasure declares the notes and parts it will delete to
`activity_log_open_erasure(notes, parts)`, a SECURITY DEFINER function that
checks they are notes and parts of the caller's workspace and records them
against the current transaction (`activity_log_erasure_pending`, no grant to
the application). After deleting them it writes its `gdpr_erase` row and calls
`activity_log_redact_erasure(row)`, which refuses unless the row is of the
caller's workspace and was written in this transaction, every id in it is a
whole uuid, none of them exists any more, and they are exactly the ids this
transaction declared; it consumes the declaration, so a second call is
refused. It then replaces the `diff` of the rows about those ids (their
subject, or a quoted uuid in their `diff`, compared as uuid values) with the
marker `{"redacted": "gdpr_erase"}`. The trigger lets that UPDATE through only
inside the function, only when every column but `diff` is unchanged, and only
to the marker. The `gdpr_erase` row itself keeps its ids: it holds no content,
and it is the record that the erasure happened. Removing a declined proposal
no longer logs its title: once the proposal is gone, no erasure of its sources
can find that row.

**7. Only the erasure follows the derivation.** Emptying the bin, removing a
declined proposal and purging a project delete the rows they name; the
derivation row goes with the source and the derived note stays. A person who
distils a note and then throws the note away keeps the distillation
(ADR-0039, ADR-0041). The retention timer now also spares a note that is the
source of a recorded derivation, as it spared a `hypha_of` parent. A note
purged from the bin is not erased, and its log rows are not redacted.

**8. What an erasure does with every reference is declared.** Every foreign key
into `notes` and `note_part` is listed in `note_erasure.REFERENCES_TO_A_NOTE`
with its reach (cascade, erased, derivation, reference); a test compares the
list with the catalogue and fails on a missing, stale or duplicated entry, and
on an action that disagrees.

**9. A generation and an erasure are serialized at the write.** The erasure
locks the source and every note it finds `FOR UPDATE` before reading what was
written from them. Every generator over a note's text, when it is about to
write, holds the notes it read with `KEY SHARE` and checks that each still
exists and still reads as the text it read (`note_derivation.hold_sources`):
the distillation, the pattern and the season, the knowledge-graph extraction
asked for by a person and the unattended one. Either the generator holds
first, and the erasure waits for its commit and finds what it wrote; or the
erasure holds first, and the generator finds the source gone or its text
changed and writes nothing. The host case needs the comparison, not the
foreign key: the host survives, and only its text says that the parts the
generator read are gone. The consolidation of memory blobs holds the notes
its members cite and checks that the members still exist; the email ingest
holds the messages it writes from, and the erasure turns a message into a
tombstone before it looks for the blobs ingested from it.

## Consequences

- The eval scenario `erasure_propagation` has the agent ask for the erasure
  over MCP and be refused, then the person erase as the REST route does; it
  asserts that the derived atom existed and is not found after the erasure.
- An erasure may delete notes the caller did not name, in projects the
  request is not scoped to; the response names every one of them.
- Erasing a note merged into a large note deletes that note's distillations,
  facts and the memories citing it too; they are regenerated from what
  remains.
- The erasure never waits for a model call. A generation whose source was
  erased, or edited, while its model was reading is refused when it writes
  (`NOTE_NOT_FOUND`, `CONFLICT_STALE_VERSION`); a knowledge-graph extraction
  a person asked for reads the changed note once more, and the unattended one
  records the read as failed and reads the new text at its next pass.
- The MCP surface no longer erases. A person who used it over stdio erases
  from the web app or REST.
- A test fixture that stamps `origin_model_id` on a hand-made note must record
  a source (`tests_helpers.written_by_a_model`).
- Migration 0065 counts the generated notes that record no source (their
  source was deleted for good before the derivation was recorded) and declares
  them in its log as a warning, per workspace. They are found again with
  `SELECT id FROM notes n WHERE origin_model_id IS NOT NULL AND NOT EXISTS
  (SELECT 1 FROM note_derivation d WHERE d.derived_note_id = n.id)`.

## Alternatives rejected

- **Reading `hypha_of` links.** A person may remove one or draw one between
  notes nobody generated; the erasure would then depend on an opinion.
- **A trigger deleting the derived notes on every delete of a source.**
  Emptying the bin after a distillation would destroy the distillation, which
  is the use the pipeline exists for (ADR-0041), and the search blobs, which
  have no foreign key, would survive the cascade.
- **Keeping what a person rewrote.** Nothing tells whether an edit removed the
  erased content, so the exception could not be checked by anyone; a person
  who wants to keep something writes a new note, which no generator wrote.
- **Erasing only blobs left with no other source** (ADR-0005). A consolidated
  concept or an agent's memory citing two notes holds the erased text whatever
  else it cites.
- **Deleting only the host's derivatives generated after the merge.** No merge
  time is recorded per part; the revision log has it only by inference.
- **Holding the sources before the read** (the first delivery). The lock
  lasted through the model call, so the person's erasure waited for it, for
  seconds or minutes; and a generator that forgot to hold before reading
  (the knowledge-graph extraction) escaped the erasure entirely. Held at the
  write with the text compared, the erasure does not wait, and the check sits
  where the generator writes, which every generator does.
- **Deleting the connector's reference or the email message with the note.**
  The next delivery or sync would read the reference or the message as new and
  store it again.
- **Keeping the email message whole and only unlinking it** (the first
  delivery, on the premise that the mailbox copy was outside Mycelium). It is
  a table of Mycelium; the person could read the erased text in the mail view
  and make the note again with one click.
- **Deleting the log rows about the note, or granting the application UPDATE
  on the log.** Either would make the log rewritable for every other purpose.
- **Taking the ids to redact from the `gdpr_erase` row alone** (the first
  delivery). The application writes that row, so the redaction would redact
  whatever the application named; matched as substrings, it redacted rows
  that named no erased id at all.

## Limits

What this does not reach, measured or by construction:

- a task a person promoted from the note, and text a person copied by hand
  into another note, task or comment. Both are the person's own acts, written
  under their name; no row records that their words came from the note, and
  the erasure does not judge what a person chose to keep;
- text a model read in one request and wrote in a later one, after the
  erasure committed: a revision written over MCP from a proposal read
  earlier, a memory an agent writes citing a host. Nothing in the later
  request says what the earlier one read; it is the same case as a person
  copying by hand;
- a generator that writes without holding its sources: the record is
  enforced at commit, the hold is not, and only the generator's own test can
  show it;
- the MCP surface, which does not erase at all until task 6568cd4d tells a
  person's stdio session from a model driving it;
- revisions of a host taken before revisions recorded their parts (August
  2026, before the migration history was folded into the baseline schema),
  which hold the body only as flat text with no part ids;
- the title of a proposal removed for good before migration 0065, in its
  `garden_review:remove` log row: the proposal is gone, and with it the
  derivation that would lead an erasure of its source to the row;
- the upstream the note was taken from: the source a connector reads and the
  mailbox an email account syncs from. Tombstones are per connector and per
  email account: a second connector delivering the same reference, or a
  connector or account deleted and created again, stores it again;
- `garden_graph_snapshot`, `search_clicks` and `classification_feedback`,
  which hold the note's id (and, for a search, the words a person typed), not
  its text;
- the note's own `audio_ref` object, which the erasure returns for the caller
  to delete; a note a model generated has none;
- a generated note whose source was deleted before migration 0065: what its
  source was is recorded nowhere (see Consequences).
