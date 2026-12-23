# ADR-0106: The erasure of a note reaches everything written from it

Status: Proposed (2026-12-07, corrected three times on 2026-12-08: after
the independent verifications of the first and the second delivery, and
after the review of the third, which left the assistant's tasks and comments
out; corrected again on 2026-12-21, when a verification found that the origin
of a text was held where a later ordinary act overwrote or deleted it, and on
2026-12-22, from a complete list of the places that keep a note's text and of
the acts that move it (the matrix, point 12), and again the same day, when a
check found two places that list missed and the list became the schema's
(point 12); task ef7d062d, project mycelium, branch 2.6; migrations 0122,
0123 and 0124).
Relates to: [ADR-0005](0005-hierarchical-memory-pgvector-hybrid-rrf.md)
(erasure by provenance), [ADR-0039](0039-fungal-decomposition-pipeline.md)
(the distillation), [ADR-0041](0041-autonomous-retention-spares-originals.md)
(which it amends), [ADR-0043](0043-human-gated-review-state-for-ai-generated-nodes.md)
(`origin_model_id`), [ADR-0076](0076-an-agent-checks-and-revises-a-person-keeps-the-last-word.md)
(the revision), [ADR-0086](0086-an-external-system-delivers-through-a-connector.md) and
[ADR-0097](0097-a-connector-reads-a-source-through-an-adapter.md) (the connectors).

This record states who may erase a note and from which surface, what the
erasure deletes beyond the note, how a generator records what entered its
model's context so that the erasure can follow it, how the database keeps a
generator, a connector, a mailbox copy and the activity log from escaping
it, and what it still does not reach.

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

The independent verification of the second delivery (revision c5392b4d)
measured four writers whose model reads a note and writes from it in the same
request, none of which recorded what it read, each with a test that left the
erased words in the database: an agent run, whose prompt carries the task's
linked notes and which writes an artifact note and an `agent` memory blob
citing the task; a Telegram assistant turn that reads a note with `get_note`
and answers, stored in `telegram_conversations` and `telegram_assistant_jobs`;
the same turn copying the note into a new one with `create_note`; and a reply
drafted for the next message of a thread, written from every message of the
thread, one of which became a tombstone. It read the same of the draft's
context retrieved from memory. It also observed that inside one transaction
the application can declare a note it never erased, purge it and redact its
log rows; that a mailbox whose UIDVALIDITY is reset lists a tombstoned message
under a new provider id, and the tombstone, having emptied the `Message-ID`,
could not recognise it; and that a downgrade and upgrade of migration 0122
loses the tombstone markers.

The verification of 21 December 2026 (revision f2f4dcb5) measured four
ordinary acts that hid an origin from the erasure: a part merged into a note
and then, with it, into another named only the second note; a merged part
thrown away and brought back by a revision of its host named none; a
distillation purged from the bin took with it the only record that what was
distilled or merged from it came from the first note; and the replies under a
comment a model wrote went by a foreign key, their text staying in the search
index. Correcting the second showed a fifth: a revision somebody had restored
could not be deleted, because the seal of the restoring one refused to lose
its pointer, so the erasure failed whole.

The verification of that correction (revision d154ad98) measured seven more:
merged S into H and H into L, the erasure of H deleted a distillation of S and
S's revisions, because every note whose revisions had photographed a part was
taken for a note that received it; a writer holding a note that had passed its
parts on held it before the origin and deadlocked with the erasure of the
origin; the migration missed a part merged into a host and deleted for good
before it, and a host distilled with a part now in the bin; the memory of an
agent run, a consolidated memory and a fact read in a distillation survived
the erasure of its source once the distillation was purged; the edit of a part
deleted for good kept its words in the activity log; and the generators' hold
compiled to `FOR NO KEY UPDATE`, which blocks a person's edit. The correction
of 22 December starts from a list of every place and every act (point 12), and
the list found three more: restoring the revision a merge wrote failed,
because the revision photographed the moved parts at the place they had left;
after the line took 2.6's email changes, a tombstoned email message could be
made into a note again; and a browser's list of recent items, in the web app
and in the extension, and the extension's pinned item kept the title of what
was opened on the device, where no erasure reaches, so they now keep a kind
and an id and ask the API for the title each time they are shown.

The check of that correction (revision 575de057) found two places the list
did not hold, each keeping an erased note's words: the ledger of the `@`
migration of references, which copies every body it rewrote under an id the
database did not follow, so a body that went left its text there; and the
quote an unlinked mention stored as its evidence, which, the note merged into
a host, sat on a proposal between two notes that both stay, readable by every
member. It observed a third: a browser still holding its recent items under
the key of the build before the rename kept their titles until the second
load, because the web app rewrote the titled rows before it moved that key.
Every round had been complete up to the list somebody wrote by hand; the list
is now compared with the schema (point 12).

## Decision

**1. The erasure is a person's act, made where a person acts.**
`gdpr_erase_note` refuses every caller that is not a person
(`agent.person_only`): an agent's credential, a person's words turned into
calls by a model, the CLI's token, the server acting on its own. The refusal
is in the service, so REST and any later surface share it; the scope maps
keep `memory:delete`, as for the other acts a service reserves to a person.
Over MCP the tool proposes the erasure and does nothing by itself: the
person reads the proposal and confirms it in their own session, where it
runs as theirs (docs/adr/0066, task 6568cd4d). A person erases from the
web app or with `POST /notes/{id}/erase`. The closure reaches notes the
caller never named, and nothing undoes it.

**2. A generation is a recorded fact.** `note_derivation (source_note_id,
derived_note_id)` is written in the transaction that creates a note a model
wrote from other notes: a distillation, a pattern, a season, a revision
(whose sources are the original's sources and the original itself, which the
reviser read), a note an agent run or a Telegram assistant turn writes, and a
note of the person's the assistant rewrites. Every other output of a model
records what it was written from in `generation_source`: one row per output
and source, the output a note (written from an email message), a Telegram
assistant job (its reply), an email responder job (its draft), a task or a
task comment the assistant wrote, or the part of a task's work note that
holds a handoff a model wrote (`part_id`), or a fact of the knowledge graph
(`kg_edge_id`), the source a note or an email message. A note written from a
note is refused there, so that pair lives in one table.

A merge records two things before it moves the parts. Each part came from the
note it leaves and from what that note was written from (`moved_part_id`);
and the note receiving them received text of the note they leave and of
everything that note's text came from (`host_note_id`). The first says which
parts go when an origin is erased, wherever they are now; the second says
which notes held them on the way, also after a part moved on or was deleted
for good, so the erasure reaches their revisions. A note the part left before
it reached a note of the closure is not a host: it gave the text, it did not
receive it. A handoff written into a work note records the work note as a
host too. `part_id` and `moved_part_id` have no foreign key: a part moves
between `note_part` and the part bin under one id, and a restored revision
writes it again under that id, and a cascade would lose the record on the way.
The application inserts and reads both tables and neither updates nor deletes
a row; the rows go with either side through their foreign keys.

What is recorded is the whole lineage and not its last step: the sources, and
every note and message those came from when the text was written
(`note_lineage.lineage`). A step between is a row that goes when its note is
deleted for good, and the note at its two ends would no longer be tied. The
same holds for what is not a note: a memory that cites a note or a part cites
every note that note's text came from (`note_lineage.cited_with_origins`, in
`memory.write_memory` and in the consolidation), a fact read in a note records
the lineage of that note in `generation_source.kg_edge_id`, and an entity read
in it records it in `kg_entity_source`. A text that reached a source after
something was written from it is not in the lineage of what was written. A row
across workspaces is refused by a trigger.

**3. A generator cannot forget it.** A note carrying `origin_model_id` with no
`note_derivation` or `generation_source` row is refused when its transaction
commits (deferred constraint trigger `trg_notes_generated_have_a_source`).
The trigger fires on the insert and on a write of `origin_model_id`, so a
generated note whose source was later deleted for good stays editable. No
trigger can see a reply or a draft that names no source: what keeps those
writers honest is that each records through one function
(`note_derivation.record_reads`) from one object it builds where the text
enters the prompt (point 10), and a test per writer.

**4. The erasure deletes the closure.** `services.note_erasure.gdpr_erase_note`
erases the note and what its content went into, followed until nothing new is
found:

- every note recorded as derived from a note of the closure, at any depth;
- every part whose text came out of a note of the closure into another note,
  through any number of merges, live or in the part bin, and every revision
  that photographed one of those parts in a note that received it (the
  *host*, `generation_source.host_note_id`), also of a host that has passed
  the part on or deleted it for good. A host's own parts stay, also those it
  merged on into a later note;
- every handoff a model wrote from a note of the closure, a host or one of
  those messages: the part, live or in the part bin, in a work note that
  becomes a host and stays with its other parts. The record names the part
  and not the work note, which holds what other people and sessions wrote;
- everything generated from a host: its derived notes, its facts, and every
  memory blob that cites it. Nothing records whether a generation over the
  host came before or after the merge, so all of it goes and is generated
  again from what is left. The search blobs of the host's own parts stay:
  they mirror those parts, which stay;
- every memory blob, fact and entity recorded as read from a note of the
  closure or a host through what was written from it (point 2), after that
  note was deleted for good;
- every note a model wrote from the email message a note of the closure was
  made from, and what was written from those, at any depth;
- every Telegram assistant reply whose record names a note of the closure, a
  host or one of those messages, with its job and the conversation turns
  that job stored (each turn names its job); and every email draft whose
  record names one of them, or which answers one of those messages, which
  becomes a tombstone: status `erased`, no draft, so the message it answers
  is not drafted again and one already answered is not answered twice;
- the answer kept for a call that carried an idempotency key, when it names a
  note, part, task or comment that goes, or a host: a marker takes its place
  and the request's digest is dropped. The key stays spent and a repeat is
  refused (`idempotency.answer_erased`); with the row deleted, a repeat would
  write the text again. An answer is found by the first eight digits of an id,
  the shortest form a surface shows, so another id beginning alike loses its
  answer too;
- the search blobs of the annotations on every erased part, which quote the
  passage they are about (docs/adr/0120, indexed since 2.6.14);
- every task comment whose record names one of them, deleted with its
  revisions and with every reply under it, a person's included: a reply
  answers words that are gone, and the response names it; and every task whose record names one of them, which becomes a
  tombstone (point 10): the row stays, with its state, its workflow, its
  dependencies, its handoffs, its time entries and every other row that
  refers to it, but its title is empty, its description is gone, its
  revisions are deleted, and so are the notifications quoting its title (a
  reminder names the task in `task_id`, which dispatch gates on; a
  coordination offer, claim, decline or handoff in `subject_task_id`, which
  dispatch does not read, backfilled by migration 0122 from the
  `dedupe_key` whose format the code has written unchanged since the history
  began), the message of every handoff from it is emptied, every revision of
  its contract is emptied (a take freezes the description, and the assertions
  are written from it, docs/adr/0124) while its row stays for the commitments
  and checks that name it, and its search
  blob (indexed again from the tombstone) and every memory blob that cites
  it are deleted. A recurring task's next occurrence copies the record with
  the text, so it becomes a tombstone too;
- every workspace webhook delivery about a note of the closure or one of
  those tasks, sent or pending: its snapshot carries the title;
- for every note of the closure: every memory blob that cites it or one of its
  parts, **whatever else the blob cites**, its facts, its attachments' bytes
  (in object storage too), its revisions, the classifier's cached suggestions
  and pending jobs, and every row its foreign keys cascade.

A note in the bin and a proposal at the gate are erased like any other. The
response lists what went by kind: notes (the one named first), parts, memory
blobs, attachments and facts by id, the hosts that lost parts, the connector
references and email messages turned into tombstones, the assistant replies
deleted, the email drafts and the tasks turned into tombstones, the task
comments deleted, and how many log rows were redacted.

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
ingested from the message are deleted, the replies drafted from it become
tombstones (point 4), and the row stays with the account, the provider's
message id and the SHA-256 of the `Message-ID` header
(`erased_message_id_sha256`), so the next sync finds the message known and
stores nothing, also when the provider lists it under another id, as an
IMAP mailbox does after its UIDVALIDITY is reset. The hash names the message
without keeping the header; a message that had no `Message-ID` is recognised
by its provider id only. A tombstone is not listed, not readable and cannot be
made into a note or a task again.

**6. The activity log keeps no words of an erased note, and the application
cannot use the redaction for anything else.** The log stays append-only: the
application holds INSERT and SELECT on it and nothing else, and the trigger
refuses every DELETE and every UPDATE but one. Because the application can
write any row it likes, the ids to redact are not taken on its word. Before
deleting anything the erasure declares the notes and parts it will delete,
and the tasks and task comments of point 4, to
`activity_log_open_erasure(notes, parts, tasks, comments)`, a SECURITY
DEFINER function that checks they belong to the caller's workspace and
records them against the current transaction (`activity_log_erasure_pending`,
no grant to the application). After deleting them it writes its `gdpr_erase`
row and calls `activity_log_redact_erasure(row)`, which refuses unless the row
is of the caller's workspace and was written in this transaction, every id in
it is a whole uuid, none of the notes, parts and comments exists any more,
every task is a tombstone (no title, no description), and they are exactly the
ids this transaction declared; it consumes the declaration, so a second call is
refused. The function also finds by itself the parts of those notes that no
table holds any more, deleted for good before the erasure: those the notes'
revisions photographed, those the log records as created in them, and those
recorded as written or moved out of them. The application could not name
them, and their rows could hold their words. It then replaces the `diff` of
the rows about those ids (their subject, or a quoted uuid in their `diff`,
compared as uuid values) with the marker `{"redacted": "gdpr_erase"}`. The
edit of a part no longer logs what it wrote, only which fields changed: the
words are in the note's revision, which the erasure reaches; a row written
before that is the case the parts deleted for good are found for. The trigger lets that UPDATE through only
inside the function, only when every column but `diff` is unchanged, and only
to the marker. The `gdpr_erase` row itself keeps its ids: it holds no content,
and it is the record that the erasure happened. Removing a declined proposal
no longer logs its title: once the proposal is gone, no erasure of its sources
can find that row.

The database bounds what the redaction can reach, not who decides to erase:
the application could declare a note it never meant to erase, delete it in
the same transaction (a purge from the bin deletes the same rows an erasure
deletes) and have its rows redacted. Nothing in the database tells the two
deletes apart, and the application can erase a note anyway; what it cannot
do is redact a row about a note or part this transaction did not declare and
delete.

**7. Only the erasure follows the derivation.** Emptying the bin, removing a
declined proposal and purging a project delete the rows they name; the
derivation row goes with the source and the derived note stays, still tied
to what the source itself came from: erasing the first note of a chain
reaches the last one after the notes between were purged. A person who
distils a note and then throws the note away keeps the distillation
(ADR-0039, ADR-0041). The retention timer now also spares a note that is the
source of a recorded derivation, as it spared a `hypha_of` parent. A note
purged from the bin is not erased, and its log rows are not redacted.
Emptying the bin leaves the replies, drafts, tasks and comments written from
the note too.

**8. What an erasure does with every reference is declared.** Every foreign key
into `notes` and `note_part` is listed in `note_erasure.REFERENCES_TO_A_NOTE`
with its reach (cascade, erased, derivation, reference); a test compares the
list with the catalogue and fails on a missing, stale or duplicated entry, and
on an action that disagrees.

**9. A generation and an erasure are serialized at the write.** The erasure
locks the source `FOR UPDATE`, then, round after round, the notes written from
what it holds and the hosts that received its text, each before reading what
was written from it. Every one of those has the source among its *ancestors*:
the notes it was written from, those it received text from (kept after the
text moved on), the notes made from the email messages it was written from,
and theirs, to a fixpoint (`note_lineage.ancestors`). Every writer holds the
notes it read with all their ancestors, the ones with fewer ancestors first
and then by id (`note_lineage.hold_lineage`); a merge holds its two notes the
same way, and the purge of the bin locks its notes in that order. So a writer
that holds anything an erasure will want has already held, or is waiting for,
the note that erasure locked first. A writer holds `FOR KEY SHARE`, which
conflicts with the erasure's `FOR UPDATE` and its `DELETE` and with nothing a
person's edit takes; the merge holds its two notes `FOR NO KEY UPDATE`, since
it rewrites them. Every generator over a note's text, when it is about to
write, also checks that each note it read still exists and still reads as the
text it read (`note_derivation.hold_sources`):
the distillation, the pattern and the season, the knowledge-graph extraction
asked for by a person and the unattended one, and every write of the writers
of point 10 (`ReadSet.hold`, which also holds the email messages they read
`FOR SHARE` and refuses one that became a tombstone). Either the generator
holds first, and the erasure waits for its commit and finds what it wrote; or
the erasure holds first, and the generator finds the source gone or its text
changed and writes nothing. The host case needs the comparison, not the
foreign key: the host survives, and only its text says that the parts the
generator read are gone. The consolidation of memory blobs holds the notes
its members cite and checks that the members still exist; the email ingest
holds the messages it writes from, and the erasure turns a message into a
tombstone before it looks for the blobs ingested from it, and before it looks
for the replies and drafts written from it.

**10. A generator records what entered its context; the erasure follows the
record.** A writer whose model reads in the same request that writes does
not know before the model asks what it will read. It carries one
`note_derivation.ReadSet` through the request, adds to it each note (with the
text read) and each email message whose text enters the prompt, at the point
where it enters, and at each write holds it and records it with
`note_derivation.record_reads`:

- an agent run: the task's linked notes, the artifacts of its incoming
  handoffs, and what the task and its predecessors were written from, whose
  titles and description enter the prompt (`agent_runtime._build_context`).
  Its artifact note records them and the executor's model as
  `origin_model_id`; its memory blobs cite them besides the task; a handoff
  it writes (`write_handoff`) records them on its part. The
  observations of `read_task_notes`, `recall_memory` and `search` are
  counts, and add nothing; `set_task_state` writes no text;
- a Telegram assistant turn: the notes `get_note` returns, the notes
  `list_notes` lists (their titles and the body a title-less note shows),
  the notes and blobs `search` returns (a blob by what it cites, the blob of a
  comment by what the comment was written from), what the tasks `get_task`, `list_tasks` and `search` show were written from, and what
  the conversation's earlier replies were written from. A note it creates
  records them and the model's id; a note it rewrites records them; a task it
  creates (`create_task`), a task whose title or description it rewrites
  (`update_task`; a priority carries no text and records nothing), a
  comment it adds (`add_task_comment`) and a handoff it writes
  (`write_task_handoff`) record them; the worker holds
  them, records them against the job, sends the reply and stores the turns,
  each naming the job, in one transaction of the job's workspace. Earlier
  turns enter a new turn only if they name a job of the same workspace, whose
  record the turn can read;
- an email draft: every message of the thread and every memory blob
  retrieved for context (by what it cites).

The erasure reads both tables, as point 4 says. What a writer read in a
request is the record, not what it wrote: a reply that did not repeat the
note it read goes with the note all the same, as a distillation does; the
conversation is a cache of the last exchanges, and the draft is drafted again
only if the person asks.

A task is treated as a derived note is, with one difference: a derived note
is deleted, a task stays as a tombstone, because a workflow, other tasks and
the time booked on it depend on its id and its state. A comment depends on
nothing and is deleted. A task the model created and a task of a person's
whose text the model rewrote are emptied alike, and the rule for a note a
person rewrote applies to a task a person edited after the model: the edit
does not save it (Alternatives, "Keeping what a person rewrote").

**11. What the assistant and the email responder wrote is kept while it is
valid, and goes once deleted.** A Telegram reply and the turns of a chat still
bound to the reply's user, and a draft pending, drafted or sent, are valid
content: no retention touches them, however old. Deleted content keeps its
text for at most 90 days from the deletion (`deleted_output_retention_days`):

- a draft the person rejected loses its text 90 days after the rejection
  (`finished_at`); the row stays, so the message it answers is not drafted
  again;
- a reply and a conversation whose chat binding was removed (`/unlink`) or
  moved to another chat are marked `unbound_at` by a trigger on
  `telegram_links`, and go 90 days later; a binding restored to the same chat
  clears the mark. A chat bound to another user does not inherit the
  previous user's conversation: it goes at once;
- a member's replies (with their turns), and the drafts they asked for, in
  a workspace whose membership ended (`remove_org_member`, the only path
  that ends one short of deleting the workspace or the user; there is no
  leaving on one's own) are marked `membership_ended_at` by a trigger on
  `memberships`, and go 90 days later, the reply with its turns, the draft's
  text alone; a membership made again before then clears the mark. What the
  member wrote in their other workspaces is untouched.

  A draft is the member's only when they asked for it: the job records
  `on_demand`. An email account belongs to the workspace and records no
  member, so a draft the sync queued is the mailbox's output, whatever
  identity the sync ran under (the earliest owner, or whoever started it).
  It follows the mailbox and the workspace, and no membership marks it.

The worker's webhook loop purges them on every sweep of every workspace
(`retention.purge_deleted_assistant_outputs`), beside the terminal webhook
deliveries it already purges after 90 days. The loop now always runs, since
retention must not ride a default-off setting; it sends deliveries only when
`webhooks_enabled`.

An account deleted takes everything at once. A workspace deleted takes its
replies and drafts by cascade, and a trigger on the replies takes their turns
from the conversation; any reply that goes does the same. A user deleted
takes their replies and drafts by cascade, and their chat's conversation,
which names its user. An email message or account deleted takes its drafts by
cascade. The jobs and the drafts were already removed by cascade before this
point; the turns were not, and are now.

**12. The matrix: every place that keeps a note's text, and every act that
moves it.** The erasure is checked place by place and act by act. A place is
where text written from a note is kept; an act is what happened to the text
between the note and that place. Each cell plants a marker in a source note,
carries it through the act to an intermediate note, writes the place from
that note through the product's own path, with a second marker of the
product's own, and has the person erase the source. Before the erasure it
checks that the place still holds the product's marker: a cell whose act
took the product with it (a memory citing only a note that was purged goes
with the purge) would otherwise pass without testing anything, and that is
why the free memory of the matrix cites a second note, as an agent run's
memory cites its task. It then asserts that no column of any
table holds the marker (every text, JSON, byte, search-vector and array
column of every table, read as the owner), that an unrelated note with the
same place written from it keeps every copy of its own marker, and that a
host keeps its own part. Measured against the matrix itself: with the
memory's lineage switched off, the three memory cells of "distilled, then
purged" fail with the memory's text left, and before the product's marker
was checked the same sabotage passed; with the host record switched off, the
cells of "merged, then the part deleted for good" fail with the host's
revision left. Every cell marked `cell` below is
`core/tests/test_note_erasure_matrix.py::test_cell[<place>-<act>]`, with the
place and the act as written here.

- **A1**: the place is written from the source itself;
- **A2**: from a distillation of the source;
- **A3**: from a distillation of the source, which is then purged from the bin;
- **A4**: from a host the source was merged into;
- **A5**: from a host the source was merged into, and the host is then purged (the source, which the merge put in the bin, restored first: emptying the bin purges every note in it, and a purged source cannot be erased);
- **A6**: from the last of two notes the source was merged through (source into host, host into last);
- **A7**: the same, the middle note purged before the place is written (the source restored first, as in A5);
- **A8**: from a host, after which the source's part is deleted for good from the host;
- **A9**: from a host whose revision brought back, under its own id, the source's part deleted for good;
- **A10**: from the source, which is then put in the bin;
- **A11**: from the source, after it was put in the bin and restored;
- **A12**: from the source, after it was moved to another project.

| place | A1 | A2 | A3 | A4 | A5 | A6 | A7 | A8 | A9 | A10 | A11 | A12 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| distilled note | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell |
| agent run memory | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell |
| free memory | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell |
| consolidated memory | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell |
| kg fact | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell |
| kg entity | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell |
| assistant note | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell |
| assistant rewritten note | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell |
| assistant task | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell |
| assistant comment | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell |
| assistant handoff | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell |
| telegram reply | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell |
| email draft | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell | cell |

The acts that are not a column, and the places that are not a row:

| place or act | test, or why the cell is impossible |
|---|---|
| the source's own parts, revisions, search blobs, turns and satellite rows | every cell above: the scan reads them too |
| a migration's backfill, for a memory, a consolidated memory, a fact, an entity | `test_note_erasure_matrix.py::test_written_from_a_distillation_before_the_migration[<place>]` |
| a migration's backfill, for a merged part deleted for good and a host distilled with a part now in the bin | `test_verify_ef7d062d_r4_attacks.py::test_what_the_backfill_must_tie[<case>]`, `test_note_derivation_backfill.py::test_the_backfill_follows_a_text_to_its_origin` |
| the erasure of a note in between (nothing unrelated goes) | `test_note_erasure_matrix.py::test_the_erasure_of_a_middle_note_leaves_what_came_before_it`, `test_verify_ef7d062d_r4_attacks.py::test_the_erasure_of_a_passing_host_leaves_what_the_first_note_gave`, `::test_the_erasure_of_the_only_host_leaves_what_the_first_note_gave` |
| a host's own part merged on, the source erased | `test_note_erasure_matrix.py::test_the_erasure_of_the_source_leaves_the_host_s_own_part_merged_on` |
| the activity log: an edit of a part, in the note or in a host, the part deleted for good | `test_verify_ef7d062d_r4_attacks.py::test_the_log_of_a_part_deleted_for_good_keeps_no_words[<case>]`, `test_note_erasure_derivatives.py::test_the_log_keeps_no_words_of_an_erased_note` |
| an answer kept for an idempotency key | `test_note_erasure_handoffs.py::test_a_kept_answer_naming_what_went_is_forgotten_and_its_key_stays_spent` |
| a webhook delivery, a recurring task's next occurrence, a notification | `test_note_erasure_read_set.py::test_what_the_workspace_made_of_such_a_task_goes_with_it`, `::test_a_coordination_notification_quoting_such_a_task_goes` |
| a task's frozen contract | `test_verify_ef7d062d_port_attacks.py::test_the_contract_frozen_from_a_model_written_task_goes_with_its_text` |
| the search blobs of annotations, and replies to an annotation | `test_note_erasure_derivatives.py::test_erasure_takes_the_search_text_of_the_annotations`, `test_verify_ef7d062d_r4_attacks.py::test_a_reply_to_an_annotation_on_an_erased_part_goes` |
| attachments, in the database and in object storage | `test_note_erasure_writers.py::test_the_bytes_of_an_attachment_in_object_storage_go`, `test_note_erasure_derivatives.py::test_erasure_leaves_nothing_written_from_the_note` |
| the classifier's cache and queue | `test_note_erasure_derivatives.py::test_erasure_leaves_nothing_written_from_the_note` |
| the email message a note was made from (a tombstone), and a sync during the erasure | `test_note_erasure_writers.py::test_the_message_a_note_was_made_from_stays_a_tombstone`, `::test_a_sync_ingesting_the_message_during_the_erasure_leaves_nothing` |
| a connector's reference (a tombstone) | `test_source_sync.py::test_an_erased_recording_is_not_pulled_again`, `::test_a_takeover_does_not_bring_back_a_zapped_note_that_was_erased` |
| a later Telegram turn written from an earlier reply | `test_note_erasure_read_set.py::test_a_later_turn_written_from_an_earlier_reply_goes_too` |
| concurrent: a generator, a merge and a writer against the erasure | `test_verify_ef7d062d_r4_attacks.py::test_merges_and_generators_against_the_erasure_of_the_origin`, `::test_a_writer_locks_the_origin_before_a_note_that_passed_its_parts_on`, `::test_a_generator_s_hold_stops_only_an_erasure[<case>]` |
| split a note into two | impossible: no act of the product splits a note; a part goes to another note only by a merge, which is a column |
| import notes | impossible: the product imports workflows, not notes; a note arrives by a connector or an email, which are rows above |
| a cache of note text in the server's memory or in Redis | impossible: none is kept; Redis is configured and holds nothing of a note |
| a browser's list of recent items (`localStorage` in the web app, `chrome.storage.local` in the extension) and the extension's pinned item: a stored row is a kind and an id, the title is asked of `GET /lookup` each time the list is shown, and an item it no longer answers for leaves the list and the store | `web/src/shared/recents.test.ts::resolveRecent`, `web/src/lib/recents.test.ts::drops an item the API no longer answers for from the list and from the store`, `::asks again each time it is shown, so an item erased since the last showing leaves the list`, `::rewrites the rows an earlier build stored with their titles, in every workspace, when it loads`, `::stores what was opened as a kind and an id, with no title`, `extension/tests/recents.test.ts::drops an item the API no longer answers for from the list and from the store`, `::rewrites what an earlier build stored with titles, in every workspace, before answering`, `::stores an opened item as a kind and an id, with no title`, `::keeps the pin as a kind and an id, shows it under its current title, and drops it once gone` |

**The list is the schema's.** `services/note_erasure_places.py` declares
every table with a column that can hold text (text, character, JSON, bytes, a
search vector, an embedding, or an array of them) and every `uuid` column
with no foreign key, each as `CASCADE` (a chain of foreign keys that delete
on delete leads to it from `notes`), `ERASED` (the erasure deletes or empties
it, and the entry names the test that sees it go), `NOTHING` (no writer of
Mycelium puts a note's text there, and the entry says what the columns hold)
or `LIMIT` (named in the Limits below), with why.
`core/tests/test_note_erasure_places.py` reads the live schema and fails on
a table or column present and undeclared, declared and absent, or declared
twice (read from the declaration, which is a sequence of entries, not a
mapping); on a `CASCADE` the catalogue's foreign keys do not deliver; on an
`ERASED` whose test does not exist; on a `LIMIT` the Limits do not name. A
table added next year fails the suite until somebody says what an erasure
does with it. What the test cannot check is whether an entry's `why` is
true: that is the reader's, as it is the reviewer's of any other line.

The two places the list had missed are rows now, each fixed where the text
was copied. The ledger names its body by one of four foreign keys (a part, a
task, a comment or a suggestion, a checklist item), exactly one set, that
delete its row with the body (migration 0123), so every way a body leaves the
database takes the copy with it; a task that becomes a tombstone stays, and
the erasure deletes its rows. The ledger keeps the body because taking the
rewrite back needs it, and a checklist item and the text a suggestion
proposes have no history of their own. An unlinked mention keeps the part it
read, not its words; the queue reads the passage around the target's title
from that part each time it is shown, so the quote goes when the part goes,
by any path (migration 0124 empties the quotes stored before).

| place or act | test |
|---|---|
| the ledger of the `@` migration of references, for the source's part, a distillation's part, a task that becomes a tombstone, and a task deleted for good | `test_verify_ef7d062d_r5_attacks.py::test_the_reference_migration_ledger_keeps_no_words_of_an_erased_note[<case>]`, `test_reference_ledger_lifetime.py::test_the_ledger_rows_of_a_task_that_becomes_a_tombstone_go`, `::test_a_ledger_row_goes_with_a_task_deleted_for_good` |
| the evidence of an unlinked mention quoting a part merged into a host, and quotes stored before migration 0124 | `test_verify_ef7d062d_r5_attacks.py::test_a_mention_proposal_quoting_a_merged_part_keeps_no_words_of_it`, `test_link_proposals.py::test_an_unlinked_mention_stores_the_part_and_none_of_its_words`, `::test_the_migration_forgets_the_quotes_a_mention_proposal_stored` |
| a browser whose recent items are still under the key of the build before the rename | `web/src/lib/recents.test.ts::rewrites the titled rows a browser still holds under the name before the rename, when it loads` |
| every table that can hold text, and every reference with no foreign key | `test_note_erasure_places.py` |

## Consequences

- The eval scenario `erasure_propagation` has the person erase as the
  REST route does; it asserts that the derived atom existed and is not found after the erasure.
- An erasure may delete notes the caller did not name, in projects the
  request is not scoped to; the response names every one of them.
- Erasing a note merged into a large note deletes that note's distillations,
  facts and the memories citing it too; they are regenerated from what
  remains.
- The erasure does not wait for a model call that has not written yet. A
  generation whose source was erased, or edited, while its model was reading
  is refused when it writes (`NOTE_NOT_FOUND`, `CONFLICT_STALE_VERSION`,
  `EMAIL_MESSAGE_NOT_FOUND`); a knowledge-graph extraction a person asked for
  reads the changed note once more, and the unattended one records the read
  as failed and reads the new text at its next pass. An agent run or an
  assistant turn that has written once holds its sources to its commit, so
  an erasure of one of them waits for the rest of the run or turn, bounded by
  their step caps (`MAX_STEPS`, `assistant_max_steps`); the Telegram worker
  holds them across the send of the reply, bounded by the client's timeout.
  An agent run refused at its last write ends `failed`; one refused at a tool
  ends `blocked`; an assistant turn refused at a write, or at the worker's
  store, answers with the generic error, which is what the conversation
  keeps, and records nothing.
- A task the assistant created or rewrote from an erased note stays on the
  board with an empty title, in its state, with its assignees, tags,
  checklist, comments by people and time entries. Only the person can tell
  what it was for; the erasure response names it.
- A recurring task completed while an erasure of what it was written from
  runs meets the erasure on two rows: the completion holds the task and
  copies a record naming the note, the erasure holds the note and empties the
  task. Either one waits for the other and the completion is refused by the
  record's foreign key, or the two wait for each other and PostgreSQL aborts
  one; both are whole transactions, so the person repeats what was refused.
  This follows from the lock order and was not reproduced.
- Two notes each of which received text from the other (a part merged back
  into the note it came from) are each other's ancestors and are ordered by
  id: an erasure of one racing a writer over both can still wait for each
  other, and PostgreSQL then aborts one, whole. So can a merge that adds a
  lineage after a writer read its ancestors. The person repeats what was
  refused; the matrix's concurrent cases (point 12) did not reproduce it.
- A memory written from a note that was itself written from others cites all
  of them, and a fact records them all: the provenance a reader is shown
  lists the origins too. Emptying the bin deletes a memory left with no
  provenance; a memory written from a distillation now cites the
  distillation's source too, so it outlives the purge of the distillation
  while the source exists, as the distillation outlives the purge of its
  source (point 7).
- The retention timer spares a note an agent run or the assistant read
  before writing a note, as it spares any source in `note_derivation`; a
  note read only for a reply or a draft is not spared.
- The MCP surface no longer erases by itself: it proposes the erasure, and
  the person confirms it.
- A test fixture that stamps `origin_model_id` on a hand-made note must record
  a source (`tests_helpers.written_by_a_model`).
- Migration 0122 counts the generated notes that record no source (their
  source was deleted for good before the derivation was recorded) and declares
  them in its log as a warning, per workspace. They are found again with
  `SELECT id FROM notes n WHERE origin_model_id IS NOT NULL AND NOT EXISTS
  (SELECT 1 FROM note_derivation d WHERE d.derived_note_id = n.id)`.
- A part moved to the bin leaves `note_part`, and its row in the ledger of
  the `@` migration goes with it: restored, the part's rewrite is refused as
  never written by the migration. Migration 0123 deletes the ledger rows
  whose body was already gone, which no undo could use; migration 0124
  empties the quotes the mention proposer had stored. Neither downgrade
  brings them back.
- The downgrade of migration 0122 is lossy by design: the code before it has
  no place for what the revision records. The records go with their tables;
  the upgrade rebuilds `note_derivation` only from `hypha_of` links and
  revisions, so a note an agent or the assistant wrote reads, after a round
  trip, as a generated note with no recorded source (counted by the upgrade
  as above). An erased reference reads as `target_deleted`, which that code
  does not bring back either; an erased draft reads as `rejected`; an email
  tombstone, already emptied, reads as an empty message, and the upgrade
  does not make it a tombstone again. No erased content comes back through
  the round trip; the markers and the records do not either.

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
- **Keeping the origin on the part** (`merged_from_note_id`, before the
  verification of 21 December). One column names one note, the last; and the
  part is deleted and written again by the bin and by a restored revision,
  each of which would have to carry it.
- **Refusing to purge a note that something was written from.** The bin could
  not be emptied after a distillation, which point 7 keeps possible.
- **Keeping a person's reply to a deleted comment.** It would have to hang on
  an emptied comment, and it quotes or answers what was erased.
- **Deleting only the host's derivatives generated after the merge.** No merge
  time is recorded per part; the revision log has it only by inference.
- **Holding the sources before the read** (the first delivery). The lock
  lasted through the model call, so the person's erasure waited for it, for
  seconds or minutes; and a generator that forgot to hold before reading
  (the knowledge-graph extraction) escaped the erasure entirely. Held at the
  write with the text compared, the erasure does not wait, and the check sits
  where the generator writes, which every generator does.
- **Declaring the writers that read and write in one request a limit** (the
  second delivery, which declared only text read in one request and written
  in a later one). The request that writes is the one that read: what it read
  is known there, and not recording it is a choice, not a limit.
- **Reverting the fields the assistant's `update_task` wrote to the revision
  before it.** The revision before photographs the whole task, so a revert
  would also undo what a person changed since, or keep, in a field the model
  did not write but a person filled from its text, the words the erasure
  takes; every later revision photographs the model's text too and would go
  anyway; and the revert would itself write a revision and log row. As for a
  note, nothing tells whether a later edit removed what the model wrote, so
  the task's text goes whole.
- **Deleting a task written from what went.** Its dependencies, handoffs,
  time entries and workflow history would go with it, or block it.
- **Searching the tables for the note's text and redacting what matches.** A
  model that paraphrases or translates leaves nothing to match, and a match
  says only that the words are there, not that they came from the note.
- **Columns on each output naming its sources.** A reply reads several notes;
  an array column has no foreign key, so a source deleted for good would leave
  ids naming nothing, and each output would need its own lookup. One table
  keyed by output and source has the foreign keys and one lookup.
- **Deleting a draft written from what went.** The next sync would draft the
  message again, and a message already answered would get a second draft.
- **Keeping the `Message-ID` on the tombstone.** It identifies the message
  as well as its hash does and keeps a header the erasure emptied.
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
  the erasure does not judge what a person chose to keep. So are the words a
  person's comment quotes to anchor on the description of a task that
  becomes a tombstone (`comments`): the person chose them, and the comment
  stays theirs;
- text a model read in one request and wrote in a later one, after the
  erasure committed: an external agent that reads a note over MCP or REST and
  writes a note, a revision or a memory in a later call. The server never sees
  that model's context: nothing in the later request says what the earlier
  one read, and it is the same case as a person copying by hand. The
  writers whose model runs inside Mycelium read and write in one request and
  record it (point 10). The tables that exist to carry such an agent's words
  are named here: an outside agent session's title, messages and exchanges
  (`agent_sessions`, `agent_session_messages`, `agent_session_exchanges`), the
  instruction of an order that starts one on a person's machine
  (`agent_orders`, written by the person, or proposed by a model and
  confirmed by them), a request for a person's decision (`decision_requests`), an escalation's
  detail (`task_escalations`), the reason of a decision taken under a
  workspace's delegation (`delegated_decision`), the evidence an outside link
  proposer sends (`link_proposal`), and a report and its messages
  (`user_reports`, `user_report_messages`);
- `adjudications` and `adjudication_steps`:
  `note_conflict.detect_and_open_conflict` writes the first 500 characters of
  a note's body there, and no path of the product calls it. Whoever wires it
  adds the tables to the erasure and changes their entries in
  `note_erasure_places`;
- the title of a person's work note on a task that becomes a tombstone: the
  work note is born with the task's title (`notes.create_note_for_task`),
  and it is the person's note, with their text, its own revisions and log
  rows. Nothing records whether the person kept the title, and emptying a
  person's note is not the tombstone's rule; the agent's work note is a
  derived note and goes (point 4);
- what the record of a check quotes: the commands, attacks and notes a
  checker reported on a task that becomes a tombstone (`task_verifications`)
  are the checker's words about the work, kept as the evidence of a close;
- a generator that writes without holding its sources, or a reply writer that
  stores a reply without recording it: the note's record is enforced at
  commit, the hold and the reply's record are not, and only the writer's own
  test can show it;
- Telegram turns and replies, and email drafts, stored before migration
  0122: they name no source, so an erasure of a note does not reach them.
  While valid they stay as long as they are valid, as any valid content does
  (point 11): that is the owner's choice. They go when deleted, after at
  most 90 days, and with the account. A reply or conversation of a chat
  already bound to nobody at the migration, and a reply of a user no longer
  a member of its workspace at the migration, counts its 90 days from the
  migration, since the unlink or the removal was never recorded. A draft
  stored before 0122 does not say whether a person asked for it: the sync
  and an on-demand request record the same `user_id`. Every such draft
  counts as the mailbox's, the reading that never deletes a valid draft, so
  one a removed member had asked for stays while its message, account and
  workspace stay.
  A turn stored before 0122
  names no job: it no longer enters a new turn's context, does not go with
  its workspace, and goes with the chat's conversation, by user, by unlink or
  by rotation (twelve turns per chat, two per reply);
- an email message with no `Message-ID` header, listed again under another
  provider id after its tombstone: nothing content-independent names it;
- revisions of a host taken before revisions recorded their parts (August
  2026, before the migration history was folded into the baseline schema),
  which hold the body only as flat text with no part ids;
- the title of a proposal removed for good before migration 0122, in its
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
- a generated note whose source was deleted before migration 0122: what its
  source was is recorded nowhere (see Consequences);
- a part merged twice before migration 0122, when no revision of the first
  note photographed it: the part named only the second note, and the
  migration rebuilds the first from the revisions alone. A part merged back
  into a note that held it before keeps that note's first photograph, so the
  migration reads that note as an earlier holder only;
- the titles an earlier build stored in a browser's list of recent items,
  on a browser that has not loaded the web app since: the web app rewrites
  them when it loads, the extension when its worker starts, and a browser
  that does neither keeps them. A list already on screen when the note is
  erased keeps its row until it is shown again;
- a row of the activity log that holds a part's words, written before this
  revision, for a part deleted for good whose note no revision photographed
  and no log row names as its note.
