# ADR-0106: The erasure of a note takes what is only its own, and names the rest

Status: Accepted (2026-12-24, by Angelo in session, in place of the wider
erasure this record proposed on 2026-12-07; task ef7d062d, project mycelium,
branch 2.6; migrations 0122, 0123 and 0124).
Relates to: [ADR-0005](0005-hierarchical-memory-pgvector-hybrid-rrf.md)
(erasure by provenance), [ADR-0039](0039-fungal-decomposition-pipeline.md)
(the distillation), [ADR-0041](0041-autonomous-retention-spares-originals.md)
(which it amends), [ADR-0043](0043-human-gated-review-state-for-ai-generated-nodes.md)
(`origin_model_id`), [ADR-0066](0066-a-person-decides-an-agent-carries-it-out.md)
(the confirmation), [ADR-0086](0086-an-external-system-delivers-through-a-connector.md)
and [ADR-0097](0097-a-connector-reads-a-source-through-an-adapter.md) (the
connectors).

## Context

`gdpr_erase_note` deleted a note, its search blobs and its facts, and left
what a model had written from it: measured in the eval scenario
`erasure_propagation`, the note distilled from the source was still the first
hit of the query that had found the source, 3 times out of 3. A connector or a
mailbox could also bring the note back at the next sync.

Mycelium is a network: a note is merged into others, cited, read by an
assistant that then writes a task, a comment or a reply. An erasure that
followed every word through it was built and measured. It emptied the title
and description of tasks, deleted comments with the replies people had written
under them, deleted memories and distillations that had other sources, and
removed the revisions of notes that had only received a merged part. It took
from people work they had not asked to lose.

## Decision

The erasure deletes what it can without taking anything else apart, and says
what it left.

**1. It is a person's act.** Every caller that is not a person is refused
(`agent.person_only`), in the service, so every surface shares it. Over MCP
the tool proposes the erasure and the person confirms it in their own session.

**2. What goes** (`services.note_erasure`):

- the note, in the bin or not, with its parts live and in the part bin, its
  revisions, its attachments and their bytes, the facts read in it, its search
  blobs and those of the annotations on it, the classifier's suggestions and
  pending jobs, and the webhook deliveries that carry its title. Its rows of
  the activity log keep who, when and what, and lose their `diff`;
- its distillations, and theirs, when every source recorded for them goes too
  and nothing was done to them since: no change of title or text by anybody
  through any surface, no part added, moved or binned, no merge, no handoff, no
  comment, no attachment, no checklist item, and nobody protected them;
- a memory all of whose citations point to what goes, when a model derived it
  (`memory_blobs.origin_model_id`);
- the text of every release of methods made from it
  ([ADR-0199](0199-a-persons-methods-are-a-release-they-approve.md)), whoever
  the release is of. It holds the note's bytes as they were, so it is a copy
  and not something written from it. The release is withdrawn, active or not:
  its row stays with its digest and dates, and the person who confirms the
  erasure reads first how many there are, how many are in use and how many are
  other people's.

**3. What stays, as it was, and is named in the response** by kind and id
(`kept`): everything else written from the note. Tasks, comments and the
replies to them, the assistant's replies, email drafts; every note that is not
an untouched distillation, so patterns, seasons, revisions of a proposal, what
an agent run or the assistant wrote, and a note another was merged into, with
the merged part; the facts read in those notes; and every memory a person
wrote, that names no model, or that cites something else. A memory that stays
loses its citation of the note, and with none left it is reached by no bin or
retention, which look a memory up by what it cites.

When it is not certain that something is only the note's, it stays:

- only a distillation is written from one note and nothing else. A pattern or
  a season has several sources, and one deleted for good leaves no record. An
  agent run reads the task, and the assistant the conversation, which no
  record holds;
- the distilled note is the one the `hypha_of` link names. If it was deleted
  for good, or a person removed the link, the record alone does not say what
  the text came from, and the distillation stays;
- whether a distillation changed is read from the activity log, which is never
  thinned, and who changed it is not asked: a text a person dictated over
  Telegram or had an agent write is logged as the agent's act;
- the record names the whole lineage and not which source was read directly,
  so a distillation of a note another had been merged into stays when only the
  second is erased.

**4. Nothing brings the note back.** The reference a connector delivered it
from and the copy of the email message it was made from stay as tombstones
with no content, so the next delivery or sync finds them known and writes
nothing. The email tombstone keeps the provider's id and the SHA-256 of the
`Message-ID`, which recognises the message under a new provider id. An answer
kept for an idempotency key that names something erased is replaced by a
marker and the key stays spent, so a repeated call does not write the text
again.

**5. A generation is a recorded fact.** `note_derivation` holds the pairs of
notes, `generation_source` every other output, written in the transaction that
writes the output and never updated. A note carrying `origin_model_id` with no
record is refused at commit. The erasure reads both, to decide what goes and
to name what stays. Only the erasure follows them: emptying the bin keeps a
distillation, and the retention timer spares a note something was written from.

**6. A generation and an erasure are serialized at the write.** The erasure
locks the note `FOR UPDATE`, then the notes written from it. A generator,
when it is about to write, holds the notes it read and those their text came
through `FOR KEY SHARE`, the ones with fewer ancestors first
(`services.note_lineage`), and checks that they still read as what it read.
Either the erasure waits for the commit and finds what was written, or the
generator finds the source gone and writes nothing. The erasure never waits
for a model that has not written yet.

An act on what a note contains (a part, a comment on one, a file, a checklist
item) holds that note the same way before it writes (`note_lineage.hold_note`).
The erasure reads from what is committed whether somebody worked on a
distillation, so it waits for an act still open and finds it, or the act finds
no note. The lock is shared: two people write two parts of one note without
waiting. From 2.6.17 to 2.6.19 the writers of a part and of a comment locked
the part alone, and an edit answered as saved could go with the note (task
ffd568dd).

**7. The log is redacted by the database.** The application may only insert
into the activity log. The erasure declares the ids to
`activity_log_open_erasure` before deleting them, and
`activity_log_redact_erasure` replaces the `diff` of the rows about them once
they are gone, refusing any id not declared in the same transaction.

**8. Copies beside the note are not kept.** The ledger of the `@` migration of
references goes with the body it copies, a mention proposal keeps the part it
read and not its words, the log names the fields an edit changed and not their
text, and a browser's list of recent items holds a kind and an id.

**9. What the assistant and the email responder wrote has its own retention.**
It is kept while it is valid. Once deleted (a draft rejected, a chat unlinked
or moved, a membership ended) its text goes at most
`deleted_output_retention_days` (90) later (`services.retention`).

## Consequences

- An erasure may delete a note the caller did not name; `note_ids` lists it.
- The person who wants the rest gone reads `kept` and deals with each thing
  by its ordinary acts.
- A foreign key into a note is declared in
  `note_erasure.REFERENCES_TO_A_NOTE` with what happens to it, and a test
  compares the list with the schema. The same test file declares every `uuid`
  column with no foreign key, so a new one fails until it is classified.
- The declaration functions still accept tasks and comments, and an email
  draft may still have the status `erased`: the wider erasure used them and
  nothing does now.

## Alternatives rejected

- **Erase everything written from the note, followed to the end.** Built and
  measured (Context): tasks emptied, people's replies deleted, memories with
  other sources deleted, the history of other notes removed. It also needed a
  declaration for every place that can hold text and grew with each check,
  and still could not follow a paraphrase or a copy made by hand.
- **Delete the note alone.** The distillation, which is the note again in
  fewer words, stays the first hit of the search.
- **Ask the person about each derived thing during the erasure.** The erasure
  would wait on answers. The list in the response asks the same question
  after the note is gone.
- **Delete every note a model wrote only from notes that go, unless a person
  edited it.** Built first. It deleted a note the assistant had written from
  the erased one and from a task of the person, a pattern whose other source
  was gone, a text the person had dictated over Telegram or asked an agent to
  write, files and checklist items the person had put in, and memories the
  person had written.
- **Read `hypha_of` links alone.** A person may draw one: it says what
  somebody thinks, not what a model read. It is read together with the record.

## Limits

- Words of the erased note can survive in everything the response names, and
  in what no record ties to it: text a person copied by hand, a task a person
  promoted from it, and what an outside agent wrote in a later call.
- A distillation whose text an outside caller supplied is deleted like any
  other: the call says it is the distillation of that note, and nothing
  records what else the caller had read.
- A generation recorded before migration 0122 may name no source, and is then
  neither erased nor named.
- A merged part keeps the id of the note it came from
  (`merged_from_note_id`), and the record of the erasure in the activity log
  keeps the ids it erased. Neither holds text.
- The source a connector or a mailbox reads is not touched, and a connector or
  account deleted and created again has no tombstones.
