# ADR-0122: A question to a person is a record, answered from any interface, the session first

Status: Accepted (2026-12-15, by Angelo in session; proposed the same day;
task 4fd0eee5, project mycelium, branch decision-requests-adr; design note
7c5de1c9). Amends
[ADR-0104](0104-a-task-returns-to-a-person-as-a-decision.md) (the proposal
and the resolution of an escalation stop being free text) and
[ADR-0079](0079-a-person-writes-to-a-session-through-its-inbox.md) (a message
from the sessions page is not how a person answers a question). Relates to:
[ADR-0066](0066-a-person-decides-an-agent-carries-it-out.md) (a confirmation
of a reserved act, which stays separate),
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

When the person dismisses the form, or the client cannot show one, the
request stays open. The tool returns "waiting as decision `<id>`, answer
from any interface", and the agent ends its turn.

When the person answers, the session receives a content-free doorbell in its
inbox and reads the record. Its authority comes from the record, not from
the doorbell. Measured: a session woken by a peer-framed message read a
record resolved by a person, and acted on it.

A deadline never decides (ADR-0104, amendment of 2026-12-13).

### 6. A client without stateless elicitation is a declared gap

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
| One record for questions and confirmations | A confirmation is an act that the server executes, and a question's answer is not. |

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
