# ADR-0130: A person reports a problem with Mycelium, and is answered where they filed it

Status: Proposed (2026-12-21; Angelo chose option 2 of design note 4557bb7f,
project mycelium: the same-instance design plus the signed channel between
installations; branch user-reports; migration 0109). Relates to
[ADR-0002](0002-multi-tenant-optimistic-concurrency-rls.md) (the datastore
isolates tenants), [ADR-0068](0068-one-operation-registry-for-rest-and-mcp.md)
(one operation, every surface),
[ADR-0082](0082-a-notification-reaches-only-a-destination-its-person-proved.md) (where a
notification may go), [ADR-0086](0086-an-external-system-delivers-through-a-connector.md)
(an inbound connector, which this is not),
[ADR-0088](0088-the-server-alone-decides-what-an-attachment-may-render-as.md)
(what an attachment may render as),
[ADR-0111](0111-an-uploaded-file-is-stored-as-it-came.md) (an uploaded file is
stored as it came) and
[ADR-0129](0129-a-wait-says-why-and-ending-one-can-be-undone.md) (what holds a
task back).

This record decides how a person who uses Mycelium reports a problem with it,
how the report becomes work for whoever runs the installation, how that person
clarifies, rewrites and resolves it, and how the reporter is told, on the same
installation and from another one.

## Context

Public signup opened on 2026-12-18. The people who now use the hosted
installation have their own workspaces, and nothing lets them tell the operator
that something is wrong: no route, no tool, no button. Measured at 2.6
c17eadaa:

| what | measured |
|---|---|
| who reads a task, a comment, an attachment, a notification | the workspace only: each table has one policy, `org_id = app.current_org` |
| a row readable outside its workspace | two precedents, `p_memberships_self_read` and `p_telegram_links_self`, which admit the row to `app.current_user` |
| a public part of a task | none: `comments` has no visibility, and making it visible to a non-member would widen the only policy the table has |
| the inbound connector of ADR-0086 | writes into the workspace of the person who created it, with a key, and has no way back to whoever sent |
| writing into another workspace inside one transaction | `as_tenant` (db.py), used where the tenant is read from stored state, never from the request |
| other installations | the code is public and runs self-hosted; how many installations exist is not measurable from here |

Two situations, one need. A reporter on the same installation is a known user:
their identity is verified and they can be notified on the channels they
already proved. A reporter on another installation is known only to that
installation, and the two trust each other no further than a pairing a person
made on both sides.

## Decision

### The report

1. **A report is one row, `user_reports`, and its conversation is
   `user_report_messages`.** The text the reporter wrote is immutable. The
   context captured with it (interface, route, viewport, user agent, build,
   the worker of an agent that filed it) is a closed schema: an unknown key is
   refused, not stored.
2. **The installation chooses how it handles reports, once, as platform
   settings** edited by the platform administrator: `off`, `here` (a
   destination project in a workspace and the person whose name the task is
   created under) or `upstream` (a paired installation that receives them).
   The task starts in the initial state of the destination's workflow, as any
   task does there: a separate setting for it would be a second place where
   the workflow's entry is decided. With `off` no surface offers to report.
3. **The reporter never chooses where the report goes, who works it, its
   priority or its state.** Those are the destination's.

### Same installation

4. **Filing creates the report and its task in one transaction.** The request
   is authenticated in the reporter's workspace; the service reads the
   destination from the platform settings, enters it with `as_tenant` as the
   configured person, writes the report and creates the task with actor kind
   `user_report`, and returns. A failure anywhere rolls both back.
5. **The datastore decides who reads a report.** The policy on `user_reports`
   admits a row to the workspace that handles it (`handler_org_id =
   app.current_org`) and to the person who filed it (`reporter_user_id =
   app.current_user`); `user_report_messages` admits a message through its
   report. Nothing else of the task crosses: not the description, not the
   comments, not the attachments, not the state.
6. **The reporter sees a phase, never the workflow:** `received`,
   `in_progress`, `awaiting_you`, `resolved`, `wont_do`, `withdrawn`. It is
   derived when read, from the task's state flags (`is_initial`,
   `is_terminal`, `closes_work`, `close_evidence`), the open question and the
   withdrawal. There is no stored phase to keep in step.
7. **The operator answers with a public message.** A message to the reporter
   is written from the task's window or through the operation that writes it
   (so an agent can draft one), and may ask for an answer. A message that asks
   holds the task back exactly as a dependency does, with the reason "waits for
   the reporter's answer", until the reporter answers or the operator
   withdraws the question.
8. **The specification is the task's description,** rewritten freely by the
   operator or an agent. It never leaves the workspace, so it can be corrected
   without exposing the reasoning behind it.
9. **Resolution is the operator's, confirmation is the reporter's.** When the
   task reaches a terminal state the reporter is notified, in words that say
   solved or closed without a fix, with the last public message. That notice
   has the cap on repeats counted per report: ten reports ended in one hour
   do not silence the eleventh. A task put in the bin has not ended, since the
   bin gives it back: no notice is sent, and the reporter who opens the report
   reads it as closed without a fix while it is there. The reporter
   may confirm, or say the problem is still there: the second is a message
   that asks a task whose work has ended back to the workflow's initial
   state. A task still being worked stays with whoever works it. When
   something refuses the move (the workflow, a task in the bin) the message
   is kept, the reporter is answered as usual, and the task's owner is told
   and decides. The reporter may withdraw a report; that is a message and a
   request, never a state change. What follows a withdrawal that was being
   written at the same time, from either side, is refused as what follows one
   already written: the operator's answer included, whose question would hold
   a task nobody can release by answering.
10. **The reporter is notified in their own workspace,** through the channels
    they proved there (ADR-0082), and the task's owner in theirs: the
    person accountable for the task, as for an escalation, who follows a
    transfer of the task where an assignee may be a model. When that person
    has left the workspace or is a guest in it, neither of which hands over
    their tasks, an owner of the workspace is told in their place and asks
    the task back. A task deleted for good is told of the same way. Each
    message records when the reporter first read it.
11. **The task is recognised by its report,** not by a tag that could be
    removed by hand: the task window shows the reporter and the conversation,
    and the task list filters on "has a report" and on "the reporter answered
    and waits for you".

### Every interface

12. **One operation per act, bound to REST, MCP and the CLI** (ADR-0068):
    `reports.file`, `reports.mine`, `reports.read`, `reports.reply` for the
    reporter; `reports.answer`, `reports.question_withdraw` for the operator.
    An agent files under its own identity on behalf of its person, and the
    report says so. Filing is not a reserved act: it reaches the operator, who
    decides everything that follows.
13. **The web adds a button in the top bar** that captures the visible page,
    opens the form, and shows the real outcome; and a page that lists the
    person's reports with their conversations.

### Between installations

14. **One signed channel, one direction.** The reporting installation always
    calls; the receiving one never calls back. Replies travel in a feed the
    reporting installation reads with a cursor. The receiver never needs the
    reporter's address, and the reporter's installation needs no public route.
15. **Pairing:** a platform administrator of the receiver creates a source and
    reads a one-time code (40 bits, 15 minutes, stored as a keyed digest). The
    administrator of the reporting installation enters the address and the
    code; the reporting installation generates an Ed25519 key pair and sends
    only the public half. Both sides show the same fingerprint. Rotating the
    key is pairing again.
16. **Every call but pairing carries a token signed with that key** (EdDSA,
    at most 120 s, single use by `jti`, bound to the method, the path and the
    SHA-256 of the body; a file is bound by the hash and size the signed part
    declares). The receiver checks the signature before it reads the body,
    and a source it suspended is refused after the signature check. What the
    header was accepted on, the source's state, its key and the token's end,
    is read again under the source's row once the body is in, in the
    transaction that spends the token: the caller decides how long a body
    takes, and a suspension must hold against one already on its way. One
    clock, the database's, says what has expired.
17. **The wire contract is one module in core** used by both sides: the schema
    is closed at every level, the reporter is declared (name, handle) and
    shown as declared, in the task and in a notification alike, with the
    installation that declares them. A report and a message each carry a key
    of the sender's: sent again they are one, and the answer is the report as
    it is now. What cannot be read is refused as such, never a fault, which a
    sender would retry for ever. The receiver's text from a source is rendered
    inert. A report arriving through a source becomes a report like any other,
    with the source instead of a reporter user.
18. **On the reporting installation the report is the same row**, handled
    `upstream`: it is the outbox (delivery state, attempts, backoff) and the
    projection of what the receiver says (phase, public messages). The first
    delivery is attempted inside the request, so the reporter sees the real
    outcome; the worker retries after that.
19. **Outbound calls go through `PublicOnlyTransport`**: https only, public
    addresses only, connected to the resolved address, no redirects, answers
    read capped.

### Hostile input

20. **Report text is data.** The task description quotes it in one fenced
    block whose fence is longer than any backtick run inside it, under a
    sentence saying it was written outside the workspace and is to be read as
    data. The editor renders it as code, references and mentions are read in
    prose only, so nothing inside it resolves, and an agent reading the task
    reads that sentence before the text. The task's title, read alone in
    lists, says that its words are reported, and a name chosen outside the
    workspace (an agent's, a paired installation's, its reporter's) stands in
    the description as inline code on one line. Attachments pass the extension
    allowlist and the content sniff of `attachments`, and are stored as they
    came, a screenshot included (ADR-0111): what protects whoever opens one is
    the type it may render as (ADR-0088), not a rewrite of its bytes.
21. **Limits are stated in the resource they protect:** bytes per reporter
    and per source per day, counting everything the writer put in the row and
    the row itself, so that an action with no text is not free; the body size before it is read, and the signed
    calls per origin per hour. The filings and messages of one reporter, or
    of one source, wait for each other, so the limit holds for requests sent
    at once, and a key sent twice is one report; the same key with another
    text is refused. The platform administrator can suspend a
    reporter or a source.

## Consequences

- A new actor kind, `user_report`, enters the activity log's CHECK
  constraints.
- A task whose report has an open question to its reporter is held back, as
  one with an unmet dependency is: `readiness.held_back` reads it, and the
  start trigger refuses to start it, through `task_awaits_reporter`.
- On the receiving installation, three platform-level tables without a
  tenant: `report_sources` (the paired installations and their keys),
  `report_source_tokens` (the `jti` already spent, until they expire) and
  `report_feed` (each source's changed reports, by sequence: a message, an
  answer, a move of the task, its start, the bin). Editing the workflow so
  that a state means another phase is not among them: the source learns the
  new phase with the report's next change. A change
  marks its row there, and the commit numbers it, under a lock of the source
  taken after every other: the numbers follow the order of the commits, so a
  cursor passes over nothing, and a transaction that moves several tasks holds
  up nobody who writes on another report of the same source. Taken where the
  change was written, that lock deadlocked an operator's answer with an
  assistant turn that moved two tasks, and the answer was lost. Whoever writes
  on a report takes its task's row before the report's, the order a move of
  the task takes them in. These tables hold no report content. What keeps one source to its own reports is a clause of the
  `user_reports` and `user_report_messages` policies, read from
  `app.current_report_source`, which is set only after a signature verifies.
- On the reporting installation, `report_link` holds the address, the key and
  the cursor of the receiver it reports to.
- The report settings live in `system_settings`. All of these are edited by
  the platform administrator only.
- New scopes: `reports:read` and `reports:write` for the reporter's agent;
  the operator's operations use the task scopes.

- A report goes with the account of its reporter: the row and its
  conversation are deleted with it. The task it became stays, and its
  description still holds the reporter's handle and the text they wrote,
  because the description is the handling workspace's to rewrite. No bound is
  set on how long: a workspace that handles reports erases them from the task.

## Alternatives rejected

- **Make the reporter a guest of the operator's workspace.** A guest reads
  the whole workspace: every task, note and memory of every other reporter.
- **Add a public flag to comments.** It would need a second policy on
  `comments` keyed on a join to tasks and reports; a defect in it exposes the
  operator's internal discussion. A separate conversation table has a policy
  that only admits what was written to be read.
- **A generic tag marks reported tasks.** A tag can be removed or reused by
  hand and then disagrees with the report; the report row is the fact.
- **A signed channel on the same installation too.** It would make Mycelium
  authenticate itself to itself, and the declared reporter would replace a
  verified one.
- **Decoding and re-encoding a screenshot before it is stored.** Decision 20
  said so until 2026-12-23, before any of it was built. It changes a file that
  is the reporter's, against ADR-0111, and between installations the stored
  bytes would no longer match the hash the signed part declares (decision 16).
- **Webhooks back to the reporting installation.** The receiver would have to
  know and reach every installation and keep its own retry queue; the
  reporting installation would need a public route.
- **Three-level read receipts with a list of readers.** On the same
  installation the reader is one identified person; between installations it
  would send who read what for no measured use. One instant, read by the
  reporter, is kept.
- **A visibility matrix so a reporter's colleagues see their reports.** No
  measured use; it enters when a workspace with several people asks.

## Limits

- `as_tenant` makes the reporter's request act in the destination workspace
  for the length of one transaction. What bounds it is the service: the
  destination comes from the platform settings, never from the request, and
  the operations inside are fixed. A defect in that service writes into the
  destination workspace as the configured person.
- A compromised paired installation can file falsehoods within its limits and
  declare any reporter. It cannot read anything but the reports it filed.
- A file attached to a report keeps the metadata it had, a photo's position
  included, and whoever reads the handling workspace can read them.
- Files in the operator's public replies are not sent to the reporter in this
  record; the message says a file exists and where to ask.
- The number of installations is unmeasured: the channel is built because the
  person decided it, and its use is measured by the reports each source files.
