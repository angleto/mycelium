# ADR-0122: A question to a person is a record, answered from any interface, the session first

Status: Accepted (2026-12-15, by Angelo in session; proposed the same day;
task 4fd0eee5, project mycelium, branch decision-requests-adr; design note
7c5de1c9). Amended 2026-12-15 (below): the person answers only through a
channel the model cannot reach, one gesture per interface; decisions 2, 6
and 7 are replaced and 5 is amended. Amended again 2026-12-15 (task
564847f4, below): questions and confirmations are one record, an option may
be an act, and decision 9 is replaced. Amended 2026-12-21 (task 5f5e8241,
below): a request says what it is about and which session asked. Amended
2026-12-22 (task 7b159e99, below): the terms an act states are confirmed with
it, and an act that would be refused is not proposed. Amends
[ADR-0104](0104-a-task-returns-to-a-person-as-a-decision.md) (the proposal
and the resolution of an escalation stop being free text) and
[ADR-0079](0079-a-person-writes-to-a-session-through-its-inbox.md) (a message
from the sessions page is not how a person answers a question). Relates to:
[ADR-0066](0066-a-person-decides-an-agent-carries-it-out.md) (a confirmation
of a reserved act, which the second amendment makes a request),
[ADR-0112](0112-a-terminal-unlocked-by-a-person-stays-the-persons.md) (the
machine is the boundary).

This record decides how an agent asks a person something and how the answer
gets back: one record per question, readable by a person, answered once from
whichever interface the person is using, and returned to the agent as the
person's answer. The record does not depend on the model or the harness.

## Context

Four mechanisms existed for "an agent waits for a person":

- the escalation (ADR-0104);
- the confirmation of a reserved act (ADR-0066);
- a message from the sessions page (ADR-0079);
- a question asked in the chat of a session.

None of them covered every interface, and each failed in a measured way:

- **The sessions page.** On 2026-12-14 the person confirmed a push from the
  sessions page on a phone. The session received the confirmation framed as
  a message from another session, so the agent correctly gave it no
  authority, and the person had to repeat it in the terminal.
- **The chat.** A question answered in the chat leaves no record. Whatever
  Mycelium learns of the answer, a model writes.
- **The escalation's binding.** `resolve` finds the escalation by task and
  reason, not by an id or by the text that was shown. A question raised
  again with the same reason takes the answer given to the earlier one.
- **The escalation's text.** Proposal and resolution are free text, so the
  person answers "1", and the notification cuts the proposal at
  `_PROPOSAL_IN_MESSAGE` characters.
- **The notification's link.** It opens the task page at its top, while the
  escalation card is at the bottom, after the connection panels. The person
  has to look for what the notification is about.
- **Readability.** Nothing enforces that the question is readable by a
  person.

The person stated three requirements (2026-12-15):

1. Read the question, discuss it and approve it from the session they are
   working in, without going to the web, and use the web only when they
   choose to.
2. The mechanism must keep working with another harness or model, for
   example OpenAI's Codex CLI.
3. Every interface must work: web, phone, terminal, sessions on the web.

## Decision

### 1. A decision request is a record

Every question an agent puts to a person is a `decision_requests` row. It
holds:

- the person;
- the subject: a task's escalation, or a session;
- the context, in prose;
- the question;
- the options, each with a key the server assigns, a label and its
  consequence;
- the recommended option and why;
- whether an answer outside the options is admitted;
- the digest of the text as shown;
- the state: open, answered, withdrawn;
- the answer, with who gave it, through which channel, and when.

A database constraint admits one answer.

The server refuses a request:

- without context;
- with an option that has no consequence;
- with labels that are bare numbers or that repeat.

A schema cannot make prose clear. It does make sure that nothing a person
needs in order to decide is missing.

An answer names the request by id and the digest it was shown. A digest that
does not match is refused, and the current text is returned. The agent
receives the label of the chosen option, never an index.

### 2. The session is the first interface, through one Mycelium tool

*Replaced by the amendment of 2026-12-15 below: an answer that reaches
the server through the session is not the person's act.*

**The tool.** An agent asks through the MCP tool `ask_person`, which creates
the record.

**How the answer stays out of the model.** In the session the question
reaches the person as an MCP elicitation: a form the client shows on behalf
of the server. The form's answer goes from the client to the server without
passing through the model, and the model sees only the tool's result.

**Stateless, as the server stays.** The server keeps its stateless
transport, authenticated on every request. It uses the stateless form of
elicitation in protocol revision 2026-07-28:

1. The first call returns `input_required` with the form and an opaque state
   naming the record.
2. The client shows the form.
3. The client calls the tool again, carrying the answer.

No server-initiated request and no transport session are involved.

**Discussing and approving.** The person discusses the question in the chat,
as with any other turn. Only the act of answering goes through the form.
When the person changes their mind in the discussion, the agent asks again
with a new request. Revising a request rewrites its text and its digest, and
an answer to the old text is refused.

**Measured on Claude Code 2.1.347, with a stateless HTTP probe server:**

- the form appears as "MCP server requests your input", with the options and
  their consequences;
- the server receives `accept` with the chosen label, and the model receives
  the tool result;
- Esc sends `cancel`;
- in auto mode the form is still shown to the person.

The same form is documented for remote connectors and for cloud sessions on
the web, where it appears as a card.

### 3. Every other interface answers the same record

- **Web.** `/decisions/<id>` shows the context, the question, and a button
  per option, with a free field when one is admitted. An open decision
  appears in Today, and at the top of its task's page, not after the panels.
- **Notification.** It carries the full text, without a cut, and a link to
  `/decisions/<id>`, which opens the decision itself.
- **Telegram buttons.** A notification on Telegram carries one button per
  option only through a callback that the server handles with no model in
  the path. A turn of the Telegram assistant is mediated by a model, so it
  cannot carry a person's answer.
- **Terminal.** A terminal the person has unlocked answers with
  `mycelium decision answer <id> <label>`.

### 4. The first answer recorded wins

The record takes the first answer. A later answer is refused, and the refusal
names the answer that won and its channel.

When the person answers on the web while the form is open in the session,
the session gets the recorded answer as soon as the form is submitted or
dismissed. A form answer that arrives after that is discarded, and the tool
result says so.

Measured: the web answer won, the form answer was discarded, and the model
received the web answer.

### 5. A question can wait

*Amended on 2026-12-15 below: there is no form to dismiss; the request
waits from its creation.*

When the person dismisses the form, or the client cannot show one, the
request stays open. The tool returns "waiting as decision `<id>`, answer
from any interface", and the agent ends its turn.

When the person answers, the session receives a content-free doorbell in its
inbox and reads the record. Its authority comes from the record, not from
the doorbell. Measured: a session woken by a peer-framed message read a
record resolved by a person, and acted on it.

A deadline never decides (ADR-0104, amendment of 2026-12-13).

### 6. A client without stateless elicitation is a declared gap

*Replaced by the amendment of 2026-12-15 below: an answer that reaches
the server through the session is not the person's act.*

**Codex CLI.** At commit c618b10 of its source, Codex implements the
stateless elicitation behind the feature `mcp_2026_07_28`, which is under
development and disabled by default. With it disabled, the tool falls back
to decision 5: the full text in the result, the answer from any other
interface, the doorbell.

**Answers typed in the chat.** An agent never records an answer typed in the
chat as the person's decision, on any client. Mycelium could not tell it
from the model's own words.

**Recording the gap.** This is recorded as a gap per client, and the
acceptance suite runs on every client listed as supported.

### 7. An answer given in the session is the person's act

*Replaced by the amendment of 2026-12-15 below: an answer that reaches
the server through the session is not the person's act.*

**Why.** The client captures the answer and the model cannot write it, so an
answer from the session's form resolves an escalation like an answer on the
web. The person chose this on 2026-12-15, on the condition that it holds
whatever the harness or model, which the protocol-level form satisfies.

**Limits.**

- The client can be configured to answer on the person's behalf, for
  example with an `Elicitation` hook in Claude Code. That is the person's own
  configuration on their own machine, so it falls within the ADR-0112
  boundary.
- Codex's automatic modes accept only an empty form. A request always has a
  required choice with no default, so an automatic accept fails validation
  and never stands for an answer.

### 8. Escalations carry a decision request

An escalation keeps its typed reason: rounds, budget, spec or scope. Its
proposal and its resolution become a decision request. The answer binds by
the request's id, which removes the binding by task and reason and the
cut of the proposal.

### 9. A confirmation of a reserved act stays separate

In a confirmation the answer is the act: the server executes it as the
person's act, after checking the digest of its arguments and the state of
what it touches (ADR-0066). A confirmation may use the same form to reach the
person in the session, but its execution stays with the server.

## Consequences

**What gets built:**

- a migration: `decision_requests`, the escalation's link to its request, and
  the backfill of open escalations;
- the service, the REST surface and the MCP tool;
- `/decisions/<id>` on the web, and the decision first on the task page;
- the notification's full text and link;
- the model-free Telegram callback;
- the CLI command;
- the amendments to ADR-0104 and ADR-0079.

**Tests and errors:**

- an end-to-end test on a real Claude Code session drives the form, the web
  race, Esc and the doorbell;
- the same suite runs on Codex with the feature enabled;
- a refusal carries a stable code: digest mismatch, already answered, label
  unknown, unreadable request.

## Alternatives rejected

| alternative | why it was rejected |
|---|---|
| Harness hooks: a native dialog kept open by a `PermissionRequest` hook, with `PostToolUse` recording the answer | Measured to work, but only in Claude Code, which fails requirement 2. |
| A tmux popup driven by a hook | Same objection, and it needs tmux. |
| The answer typed in the chat | A model writes it, so it is indistinguishable from the model's own words. |
| A stateful MCP transport, to send the form as a server request during the call | It reopens the session that the stateless transport removed. The stateless form does the same job (measured). |
| Free text reduced to an option by a model | An error in the reduction decides in the person's place. |
| A client's channel feature | Its events are not the person's words, and it exists in one client. |
| One record for questions and confirmations | Rejected at first because a confirmation is an act the server executes; adopted by the second amendment, which found that a question's answer is often an act too. |

## Limits

- **The form stays open after an answer from elsewhere.** After a web
  answer, the session's form stays on screen until it is touched. Claude
  Code 2.1.347 and Codex do not close a form when the server cancels it
  (measured on Claude Code, and read in Codex's source). Meanwhile the
  session's turn stays blocked, and nothing is lost.
- **Not yet measured:**
  - the form in a claude.ai chat on the web;
  - Codex with the feature enabled, run live rather than read;
  - macOS.
- **What the digest proves.** It proves which text the person was shown, not
  that the text is true.

## Amendment (2026-12-15, task 4fd0eee5): the person answers through a channel the model cannot reach, one gesture per interface

Decided by Angelo in session the same day, after an adversarial review
against the reference projects and an inventory of agent harnesses. The
design note 7c5de1c9 (rev. 5 and later) holds the evidence.

### Why decisions 2, 6 and 7 were wrong

**The session's answer is not the person's.** Decision 7 held that a model
cannot write an answer given in the session's form. That is true of the
model's tool call, not of its shell:

- the form's answer reaches the server as `input_responses` on a call
  authenticated by an agent token, the only kind the MCP transports accept
  (`mcp/src/mycelium_mcp/main.py`, `authenticate`);
- the token the CLI stores is an agent token too
  (`cli/src/mycelium_cli/terminal.py`), and the model's shell uses it;
- a model can therefore repeat the `ask_person` call with an answer of its
  own, and the server cannot tell it from the client's.

The amendment of 2026-12-08 to
[ADR-0066](0066-a-person-decides-an-agent-carries-it-out.md) already stated
that no MCP caller is known to be the person; decision 7 contradicted it.

**It was not harness-independent.** Read from each harness's source on
2026-12-15:

- form elicitation exists in about half of the harnesses surveyed, and is
  missing in several that drive any model;
- the stateless form of revision 2026-07-28 is on by default in fewer still;
- one web client gives the person about 90 seconds to answer a form.

A design that needs the form fails the requirement that it work whatever the
model and the harness.

### What replaces them

**1. Authority comes only from a channel the model cannot reach.** An answer
is the person's act only when it arrives on one of these channels:

- **Mycelium on the web and the phone**, under a person's session:
  - every page shows the open decisions in its bar, with one button per
    option;
  - `/decisions/<id>` shows the full text;
  - a push notification carries one action button per option.
- **Telegram**:
  - one button per option, through a callback that the server handles with
    no model in the path;
  - the sender must be the Telegram account linked to the person;
  - the callback data carries the request's digest, so a button for a
    revised request is refused.
- **An unlocked terminal**
  ([ADR-0112](0112-a-terminal-unlocked-by-a-person-stays-the-persons.md)):
  - `mycelium decision watch`, in a shell that is not the harness's child
    (for example the pane beside the session), shows each open decision and
    answers with one key;
  - `mycelium decision answer <id> <label>` answers in a single command.

Each channel answers with one gesture.

**2. The session is where the person reads and discusses.** The agent asks
through `ask_person`, which:

- creates the record;
- returns at once with the full text and the link to `/decisions/<id>`;
- leaves the request waiting from its creation.

The agent shows the question and the link, discusses it in the chat, and
receives the answer when it is recorded. If its tool call is still open, the
call returns the answer; otherwise the doorbell of decision 5 wakes the
session.

No form is involved, so the server stays stateless and nothing depends on
what the harness supports.

**3. Nothing typed in the session counts as an answer.** Not text in the
chat, and not a code. Two codes were weighed and rejected:

- **A time-based one-time code typed with the option.** It proves the person
  only where the model cannot see it, which is the form, so it fails in
  every harness without one. Typed in the chat, the model forwards it and
  can pair it with another option inside the code's validity.
- **A code bound to each option,** sent on Telegram or shown in Mycelium.
  It is secure, but dominated: reading it requires being on a channel of the
  person, where one click on the option is already the answer with the same
  proof, and copying, switching back and pasting add steps without adding
  security.

**4. Readability.** A request without a recommendation is refused, alongside
the refusals of decision 1.

**5. Every host has its own doorbell, declared.**

- The doorbell of decision 5 goes through the host's own adapter: the inbox
  relay of [ADR-0079](0079-a-person-writes-to-a-session-through-its-inbox.md)
  for Claude Code.
- A host without one is recorded as a gap, and its session learns the answer
  on its next call to Mycelium.
- The answer never travels in the doorbell.

**6. Executors write the same record.**

- An interrupt in an executor of
  [ADR-0121](0121-a-run-executes-in-a-client-of-the-hub.md) is a decision
  request, and the run resumes on its answer.
- ADR-0121 calls that interrupt "a confirmation with a deadline". Read
  together with this record, the deadline may end the run's wait, but it
  never decides in the person's place.

### What the person gives up

An approval typed inside the session's own input box cannot be proved to be
the person's on any harness, because the model controls that channel. The
nearest equivalent is the unlocked pane beside the session: one key, no web,
no phone.


## Amendment (2026-12-15, task 564847f4): one record for questions and confirmations; an option may be an act

Decided by Angelo in session the same day, on design note 9283e3a4 (rev. 3).
It replaces decision 9 and the rejected alternative "one record for
questions and confirmations", and amends decisions 1 and 8.

### Why decision 9 was wrong

Decision 9 kept a confirmation (ADR-0066) apart because its answer is an act
the server executes. Writing the requests of the escalations the server
raises on its own showed that a question's answer is often an act too:

- When the budget is spent, the useful answers are "set a new budget" and
  "do not do it". "Carry on" without a new budget was measured to bring the
  task straight back: the next take calls `after_spend` again
  (`services/task_leases.py`, the three call sites) and raises the same
  escalation.
- Both useful answers are acts reserved to a person (`tasks.set_budget`,
  `tasks.decide`). With two records, the person would answer the question
  and then confirm a second record, and the act would need a second
  executor next to the confirmations' own.

One record with options that may be acts removes both the second gesture
and the second executor.

### What replaces it

**Options have a kind.** An option is either:

- an `answer`, which is recorded and returned to the agent; or
- an `act`, which names an operation reserved to a person, its arguments,
  and the arguments the person may change.

Picking an act option runs the operation as the person's act, through the
one executor (`services/person_acts.run`). The executor checks the
following before running:

- the digest of the arguments shown;
- that only the arguments the option lets the person change were changed;
- that the objects the act touches are in the state they were in when the
  request was written.

An editable argument may never name one of those objects.

**A confirmation is a request about an act.** A model's call to an operation
reserved to a person (ADR-0066) writes a request with:

- subject `act`;
- the context and question taken from the operation's description, with its
  arguments named in words;
- two options: Confirm (the act) and Decline (an answer).

It expires 30 minutes after it is written, as before. The table
`person_confirmations` is migrated into `decision_requests` and dropped
(migration 0097); its endpoints become `decisions.pending`,
`decisions.show` and `decisions.answer`. The page is `/decisions/<id>`.

**The server writes the request of an escalation it raises.** The text
comes from the catalogue, in the owner's language:

- Budget spent. The options are a new budget (an act of `tasks.set_budget`
  whose limits the person may change; recommended), not doing the task (an
  act of `tasks.decide`), and an answer in the person's own words.
- Send-backs past the workflow's threshold, raised by a person's move or a
  realignment. The options are another round (an answer; recommended), not
  doing the task, and the person's own words.

An agent that escalates, or whose send-back escalates, writes the request in
place of the old free-text proposal. That proposal and the resolution are
gone (amending decision 8).

**The answer closes the escalation, and only the answer does.**

- `tasks.resolve_escalation` and its binding by task and reason are removed.
  An answer to the first question of a reason could land on the second
  question of the same reason; now an answer names the request's id and the
  digest of the text it was given.
- A trigger closes the escalation when its request is answered.
- A deferred constraint refuses an escalation without a request.
- The resolution trigger refuses to close an escalation whose request is
  still open.
- A person's move into a state that ends the work answers every open request
  of the task as `move`, naming the state. The request whose act is making
  that move is excepted.

**The record.** These columns are added to those of decision 1:

- `subject`: escalation, session or act;
- `answer_params`: the arguments the person changed;
- `answered_via`: option, other or move;
- `result`: what an act returned;
- `revised_at`, `withdrawn_at`, `expires_at`.

The following are refused by the database, not only by the service:

- an answer from anyone but the person;
- an answer to an expired request;
- a change to the text once answered.

The agent that wrote a request may revise it while it is open (`decisions.revise`),
and the digest changes with it.

### Limits

- The channel is recorded as `person_session` for every answer: the web and
  an unlocked terminal are not told apart yet. Telegram, push and the
  terminal's own channel come with tasks fd36c6d5, 53f5955a and 62cd3c0e.
- The backfill gives the escalations raised before migration 0097 the frozen
  English text of their proposal, with two options (accept, reject). A
  confirmation pending at the migration keeps its act and its expiry.

## Amendment (2026-12-21, task 5f5e8241): a request says what it does, to what, and which session asked

**Context.** Three proposals of one operation on different dependencies read
word for word the same in the person's list. The question was the
operation's description, and the asker was the identity, which every session
on one agent token shares. An escalation's row did not name its task. The
arguments that decide what an act does (silence or lift the silence, accept
or decline) were not in the list at all, and on the request's page they were
the parameter's description with "yes" after it.

**Decision.**

- **The act has a label per value.** The question says what the act does with
  a short label from the catalogue, in the person's language
  (`act.<operation id>`). Where one argument picks between acts, there is a
  label for each of its values (`act.sessions.mute.true` and `.false`).
- **The objects are named by the server**, from the operation's declared
  targets, and always with their short id. Past ten the question says how
  many are left, with a digest of which. Where the targets sit inside the
  items of one argument, as the tasks a decision closes each with the state
  it closes in, every item is one sentence naming all of its objects
  (`act_words.ITEMS_SAID`), so two items that differ in one object never read
  alike.
- **Every other argument is in the row**, by a name and in words that say
  what will be (`act_arg.*`, `act_value.*`): a level, a budget, a threshold, a
  time in the person's time zone, and what a removed value leaves. Not said
  are a null that keeps things as they are and an argument the service
  ignores. The states and transitions of a workflow are on the request's page
  and the row says so; there they are as they will be stored, what the edit
  left out included, with the states it deletes. A text past its first 80
  characters ends with an ellipsis (`services/act_words.py` lists each of
  these with the reason).
- **What an act makes is said by the code that makes it.** Which note a link
  puts above the other, and what a workflow's states are left as, come from
  the functions the service writes with (`link_ends.if_accepted`,
  `workflow.settle`), and the sentence says the outcome: "X becomes a hypha
  of Y". Words written apart from that code said a direction, "from the first
  note to the second", that was the reverse of the hypha stored. A link with
  no direction is given none.
- **What an act does to money and to time is said, argument or not.** Moving a
  time entry, or saying again that it is billed, gives it the rate its task
  has now; correcting its interval counts the pauses it had. The row says so,
  from the function that writes the entry (`entry_terms.corrected`), with the
  time counted before and after (`entry_terms.counted`, which stopping and
  pausing a timer use too). Before is what the entry counts when the row is
  read: a closed entry its duration, an open timer the time it banked and
  the segment running, if any. Compared with the duration alone, a paused
  timer with one hour counted, closed at an end four hours after its start,
  read only "End" and billed four hours. A timer left open runs from its
  start and is said to be running. Of a running timer both figures are those
  of the moment the text was written, and the question keeps those of the
  proposal. The rates before and after are in the row and
  on the page for who may read them ([ADR-0100](0100-economic-data-is-the-owners.md)), and never in the
  question, which is stored and sent. A budget is what is spent before the
  task goes back to its owner, not a ceiling: tokens and credits are counted
  once reported, so the spend can pass it. The owner is "you" to the person
  whose task it is and is named to anybody else ("before it goes back to
  @handle"), since only an owner of the workspace sets a budget, often on a
  member's task.
- **Every act does what its row says, and a test runs it.** For each act of
  the registry a person can be asked to run, a test proposes it, reads the
  row and the page, confirms it and compares what the database then holds
  with the words, for every value of a closed argument and every argument at
  least once, in both languages, whose words the test holds itself. An act
  with no such case fails.
- **Arguments that contradict each other are not put to a person.** What the
  service would refuse whatever the stored state is refused while the
  arguments are read, by the service's own check: a work note linked and
  unlinked at once, an end before its start, a link accepted with no kind, a
  workflow with no way to an end.
- **Two acts that do different things never read alike.** One test makes two
  objects with the same text for every target of every act that can be
  proposed, another two proposals that differ in one argument, for every
  argument; both read the registry, so a new act fails until it has its
  words. A third fails when an argument or a value has none in some locale.
- **A sentence travels in pieces.** Each piece says whether somebody else
  wrote it (`services/shown_text.py`). The page draws each of those in an
  element isolated from the rest, and the sentence around them has the
  direction of the interface's language. In plain text (the question, a
  message) a piece that could reorder what is around it is enclosed in
  isolate marks. One string isolated as a whole took the direction of its
  first letter: a Hebrew title drew the two ends of a dependency in reverse.
- **A text somebody wrote is cleaned before it is shown beside a
  confirmation**: control characters, bidirectional embeddings and overrides,
  isolates left open and characters with no appearance are removed. The
  joiners a script or a joined emoji needs stay, and so do characters this
  version of Unicode does not know. A title is on one line between quotation
  marks it cannot contain; a reason stands between the same marks, and like a
  context keeps its lines.
- **Who asked** is in the row, on the page and in the message: the identity,
  the session's label and its short id, because two sessions may choose one
  label. `worker_id` records the session, stamped by the database from the
  transaction's worker (migration 0119, as ADR-0115 does for revisions). The
  application cannot rewrite it.

**Alternatives rejected.** Isolating the titles with bidirectional marks
alone: they stop a title from reordering the row, not from ending its
sentence with words of its own. Taking the sentence apart in the page: the
page would have to guess where a title ends, which is what a title written
like a sentence exploits. Removing every format character: isolation already
contains the direction of a text, and removal broke Persian words and joined
emoji. A test that two different acts read differently, alone: it passes
when both sentences are false, as it did for the link. Leaving opposite acts to the request's page: the list is where a
person tells one request from another. Letting the proposing agent describe
the act: the person would confirm on the word of the proposer, not on the
arguments that run.

**Limits.**

- The page's context paragraph holds the operation's own description, in
  English in every language. What the act does and settles is said beside it
  in the person's language.
- The question is written once, in the language the person has when it is
  asked, with the names of that moment; the row and the page's fields are
  read when they are shown.
- Letters of one script that look like another's stay as written: such texts
  are told apart by the short id. A double quotation mark inside a title is
  shown as a single one.
- The question, the options and the reasons an agent writes for an escalation
  are its words by nature: they are cleaned and isolated, not checked.
- In a message (a notification, a push, Telegram, a mail) a right-to-left
  title keeps its isolate marks, two characters with no appearance: there is
  no element to isolate it with, and without them the sentence reorders.
  Copied from there into a search the title does not match, because the mark
  stays attached to the word (measured on PostgreSQL's text search and on
  ILIKE); the short id beside it is outside the marks and does. The page
  isolates with elements and copies without them.
- An act the service refuses because of the stored state (an entry already
  invoiced, a start moved past the stored end) can still be asked: the state
  may change before the answer, and the refusal then comes when it runs.
  *Narrowed by the amendment of 2026-12-22 below: not the acts on a
  workflow.*
- Two texts that share their first 80 characters differ on the request's page
  and not in the row.
- Nothing is backfilled. An act proposed before this change keeps its
  question, which a trigger forbids rewriting, and expires within 30 minutes;
  the session behind an older request was never recorded.

## Amendment (2026-12-22, task 7b159e99): the terms an act states are confirmed with it, and an act that would be refused is not proposed

**Context.** The fifth check of task 5f5e8241 found two cases where the
person confirmed something other than what ran:

- the row of a time correction states the client's rate. The rate changed
  while the page was open, and the entry was billed at the new one. The
  comparison made when an act runs covers the objects it touches, and a
  client is not one of them;
- an edit of a workflow that the service would refuse was offered like any
  other, and the refusal came after the person confirmed it.

**Decision.**

- **An act carries its terms.** What it settles from things it does not
  touch, a client's rate and whether the entry is billed, travels with the
  act by name (`terms`), in values that read the same in every language. The
  answer sends them back as read. If one is no longer so the answer is
  refused (`decision.terms_changed`), says each that changed, now and as
  read, and nothing is written. The request stays open: the page and its row
  in Oggi read again and show the current terms.
- **Terms not sent back are refused**, so a client that does not show them
  cannot confirm them.
- **The client's terms are held** from the comparison to the end of the
  transaction: a rate changed in between waits for the act.
- **A rate is told only to who may read it** (ADR-0109), in the terms and in
  the refusal. Anyone else confirms whether the entry is billed.
- **What refuses an act on a workflow is one function**
  (`services/workflow.py`, `admit_*`), asked by the act and before the
  request is written, for the person who would confirm.
- **Every request asks it** (`Operation.admit`, from
  `person_acts.write_down`): an act offered by an escalation's option was not
  asked, only one proposed by a tool.
- **An edit in which two states swap names is written.** It is valid, and it
  was refused halfway by the uniqueness of the name.

**Alternatives rejected.** Putting the terms in the request's digest: the
digest names a stored text, the refusal could not say what changed, and a
digest of a rate lets someone who may not read it test guesses. Declaring the
client a target: its state would refuse the act for any change of the client,
its address included, and the request could then never be answered. Running
the act and rolling it back when it is proposed: it would refuse everything
the act refuses, but the act is reserved to a person, and its effects outside
the transaction would not roll back.

**Limits.**

- A workflow that changes after the proposal still refuses the act when it
  runs: a task moved into a state the edit drops, for one.
- Which client a task's project has is compared, not held: a change of it in
  the instant between the comparison and the write is not seen.
- The rate the entry had, which the row states beside the new one, is not
  compared: it is what the act replaces, not what it bills.
- Where the person may edit an argument that prices the act, the terms are
  those of the arguments as proposed.
