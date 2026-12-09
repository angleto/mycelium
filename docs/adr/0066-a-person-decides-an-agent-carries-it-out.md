# ADR-0066: A person decides a suggestion; an agent may carry the decision out

Status: Accepted (2026-10-22)
Relates to: ADR-0028 (identities: a person and an assistant author symmetrically,
which is why authorship alone cannot tell them apart here). Amends the property introduced on 2026-09-15 that
accepting and rejecting a suggestion are `HUMAN_ONLY` on both surfaces: that
property stands, and this adds one way past it that does not weaken it.

## Context

Accepting a suggestion splices its text into a note part or a task description.
It is the only whole-document decision primitive the platform has, and since
2026-09-15 no credential carrying a scope list can reach it, on MCP or REST.
That fence is what makes "agents propose, never impose" true rather than
advisory.

It left one case without a path. A person decides, in conversation with an
agent, to accept several suggestions, and wants the agent to carry the decision
out rather than open the UI. The first request was for a tool that records the
person's instruction next to the accept: who decided, who executed, and the
text of the instruction.

That does not work, and the reason decides the design. The instruction would be
written by the agent. The server cannot tell an instruction a person gave from
one an agent invented, so recording it would make every accept carry a
plausible sentence and change nothing about who can dispose. The fence would
become a formality with an audit trail.

## Decision

An agent may accept a suggestion only by citing a **comment** in which a person
accepted it, and the server verifies that comment before anything is spliced
(`annotations.accept_suggestion_on_decision`, MCP tool of the same name, scope
`comments:write`). The plain `accept_suggestion` stays `HUMAN_ONLY`.

The comment is a decision when all of these hold. Each one closes a way an agent
could otherwise approve itself.

1. **Its author identity is a person.** An agent's own comment is not a decision.
2. **Every write to it was made with a person's own credential.** Its creation
   and every later edit or restore appear in the activity log as `human_api`
   with no subject, which is what a person's bearer over REST publishes. An
   agent token over REST carries its token id as subject; every MCP call over
   HTTP is `mcp_token`; the Telegram assistant's writes are its tool loop's and
   are excluded. The author column is not enough on its own: an agent running on
   an owner's token passes the admin override on `edit`, so it can rewrite the
   owner's comment while the author stays the owner. The activity log is
   append-only and never pruned, so it is the record of who wrote what. A comment
   with no creation row in it is refused.
3. **The person is still a member** with the role the UI's accept requires.
4. **It is on the same document**, a note across all its parts or a task's
   description, so one comment can decide several suggestions on one note.
5. **It was written after the suggestion.** A later edit that adds the id does
   not move its creation.
6. **It names the suggestion on an `accept` line**, by full id or a prefix of at
   least eight hex characters, and the name matches no other suggestion on the
   document.

Then the accept runs through the same code as the person's: the same stale
check, the same requirement that the caller can write the document body. Two
columns record the roles separately (migration 0023). `resolved_by` is the
executor, `decided_by_identity_id` is the person, and `decision_comment_id` is
where they decided. The activity log entry for the accept carries all three.

A refusal is `annotation.suggestion_decision_invalid` with a `reason` naming the
clause that failed. Nothing is changed.

## Consequences

The cost to the person is one comment instead of one click per suggestion. That
is the point rather than a defect: the act that carries authority is still the
person's, written with the person's login, and the agent only removes the
mechanical part.

**Limits, stated rather than discovered.**

- A credential that is a person's own bearer can write a decision. An agent
  handed a person's session token over the stdio surface publishes `human_api`
  with no subject and is indistinguishable from the person. Until 2026-11-13
  the same was true of an agent token with no assistant bound, which is what
  `mycelium auth login` stores on disk; the amendment below closes that case
  and leaves only the session token handed over by hand.
- The `accept` line is matched on its words, not on its meaning. A person who
  writes `accept` followed by an id has accepted it. The grammar is strict, so
  "do not accept X" does not match, but it is not natural-language
  understanding and does not try to be.
- A protected note still refuses every write made through an assistant
  credential, this one included. Whether a verified decision should pass that
  guard is a separate question, and it is left as it is here.

## Rejected

- **Recording the instruction the agent reports.** Unverifiable, see Context.
- **Refusing only when the proposer and the executor are the same identity.**
  Every agent session shares one identity per assistant, so a second session
  could accept the first one's proposal. Even across assistants, two agents
  approving each other is still no person deciding.
- **A pending-approval object that the person confirms with a click.** It is
  the UI accept again, with a second state machine to keep in step with it.

## Amendment (2026-11-13, task f34a0292): a stored token is never a person

`HUMAN_ONLY` used to be decided on whether the credential carried a scope
list. A token with no assistant bound carries none, so it was treated like a
person's session and reached every route and tool reserved to one: minting
tokens and assistants, approving devices, changing roles and MFA, accepting a
suggestion. That token is not a leftover. `mycelium auth login` mints it and
stores it in a file every agent session on the machine can read, so "this
request comes from a person" cannot be read off it, for the same reason this
ADR already gives for not deciding on identity: every agent session shares it.

The decision is now taken on the kind of credential.

- A person's session (the login JWT, on REST or on the stdio transport)
  reaches everything, as before. stdio accepts nothing else: it has no scope
  gate on a direct tool call and records its caller as a person, so an agent
  token presented there is refused (`auth.stdio_person_only`) and connects over
  HTTP at `/mcp` instead. Until 2026-11-16 the stdio decoder accepted an agent
  token and treated it as a person.
- Every agent credential, with or without an assistant, and a capability
  minted by one, is refused every `HUMAN_ONLY` route and tool and does not see
  the tools in the catalogue. Without an assistant it still holds every scope
  key, so ordinary work through the CLI is unchanged.
- One exception: a token may revoke itself, which only removes authority and is
  what `mycelium auth logout --revoke` does, whatever the role its request runs
  at (until 2026-11-16 the service still asked for the owner role, so a
  member's token could not log itself out). "Itself" is read from the session,
  not the request. Revoking another token stays a person's act.
- The CLI's person-only commands (`auth mfa *`, `workspace list`) ask for the
  password, run on the session it opens and close it afterwards. No flag or
  environment variable supplies the password, because a password stored once
  is readable by every agent session too.

ADR-0045 kept bare tokens at full access to limit the blast radius while the
scope gate covered only the invoice tools. The gate has covered every surface
since 2026-09-15, so that reason no longer holds.

Not covered here, and left as follow-ups: `session_writes_as_assistant` still
reads a bare token on REST as a person for protected notes and instructions,
and `mycelium auth login` and the SPA's MCP panel still mint bare tokens rather
than binding them to an assistant with a scope list. The first is closed
(2026-11-18): those guards now ask `services.caller` (ADR-0072), so a bare
token, the CLI's included, is refused on them like any agent's.

## Amendment (2026-11-26, task 1745b004): a person's suggestion is its own decision

A person who leaves a suggestion is asking the agent to integrate it or check
it. Under the decision above the agent could not act on it: it needed a
second comment with `accept <id>`, so the person had to approve, separately,
the text they had just proposed. Measured on note 61a346b6, suggestion
a10bf667.

The reason this ADR refuses a relayed instruction does not apply. The server
cannot verify an instruction the agent reports. It can verify a suggestion
exactly as it verifies a decision comment, and the proposed text is already
the person's decision about that text. Nothing in "Rejected" covers the case:
"the same identity proposes and executes" is about proposals agents write.

**Decision.** `accept_suggestion_on_decision` takes `decision_comment_id` as
optional. Without it, the suggestion is the decision. It must pass clauses
1-3 applied to itself instead of to a comment: a person is its author, every
write to it (creation, edit, restore) was made with that person's own
credential, and the person is still a member. Clauses 4-6 (same document,
written after, names the suggestion) have nothing to apply to. The same
code checks both cases (`person_who_wrote`). The stale check and the
body-write fence stay as they were. The row records `decided_by` = the
suggestion's author and `decision_comment_id` NULL. The activity log entry
for the accept says where the decision lives, `decided_in`, which is
`suggestion` or `comment`.

A suggestion an assistant wrote, or touched, still needs a person's comment.
Its refusal names the clause it fails: `author_not_a_person` for one written
under an assistant's identity, and `written_through_an_agent` for one written
or edited with an agent token under the person's identity.

An agent never rejects a person's suggestion. Rejecting was already
`HUMAN_ONLY`, so this holds by construction. The server's instructions now
say what to do instead: when the check fails, reply under the suggestion
with what was measured, and leave it open.

**Why it gives the agent nothing new.** In the UI any member may accept any
suggestion, their own included. An agent accepting a person's suggestion
does what that person could do with one click, and only in the direction
they wrote.

**Limits.**

- The limit stated above held until the amendment of 2026-12-08: a
  person's session token, handed by hand to an agent on stdio, could not
  be told apart from the person, and could also write the suggestion.
  Since then a suggestion or comment written over stdio is recorded as
  `human_stdio`, and `person_who_wrote` refuses it like one written with
  an agent token.
- In a workspace with several people, a suggestion one person leaves for
  another to weigh can now be integrated by an agent, as soon as the agent
  judges that it holds. The UI already allowed the author to accept it
  themselves, so no one gains a power they did not have. What is lost is
  that a suggestion stays open by default: someone who wants it discussed,
  and not integrated, has to say so in a reply. A per-suggestion flag would
  close the gap, and it is not built.
- A protected note still refuses every write made with an assistant's
  credential, this one included.

## Amendment (2026-12-08, task 6568cd4d): stdio is a model holding a person's token

The amendment of 2026-11-13 left one door open, and said so: a person's
session reached everything "on REST or on the stdio transport". On stdio the
person's session token is an argument the MCP client passes on every call,
and the client is a model: it chooses each call, and nothing on the transport
shows the person chose it. The session was opened as `human_api` with no
subject, a person, so through stdio a model decided that tasks would not be
done, revoked decisions, resolved escalations, approved generated text and
closed work without the check of ADR-0102, as the person; and the database's
own guard on a task waiting for a person (`caller_is_model()`) let it write.

**Decision.**

- The stdio transport opens its sessions as `human_stdio`, a kind of the
  mediated class (`services.caller`), like `human_telegram`: the credential is
  a person's, the calls are a model's. Every guard that asks whether the
  caller is a model now says yes, in the service and in the database.
  Migration 0074 adds the kind and computes a caller's class in SQL in one
  function, `caller_class()`, which `caller_is_model()` and the two recorders
  of `task_moves` now ask; a test compares it with `classify` on every kind
  the CHECK admits.
- No MCP caller is known to be the person, on either transport: over HTTP
  the transport accepts only an agent token (`server_http`), whatever flow
  issued it, a person's OAuth consent included, and over stdio a model holds
  the person's. Yet the caller may be the person, asking through a model, or
  an agent on its own, and the server cannot tell which. So an act reserved
  to a person is, on MCP, a proposal: its tool keeps the act's name and
  arguments, writes the act down for the person (`person_confirmations`,
  migration 0077) and answers `pending` with a link. The person reads the
  act on that page, every argument the act runs with named in words (an
  argument is left out only when it is not given, never because it is false,
  zero or empty) and every object by its title, with who proposed it, and
  confirms it in their own session; the operation runs then, as the person's
  act, and the row and the activity log keep the proposer. A proposal is
  bound to the person whose credential made it and to its workspace, carries
  the digest of its arguments and the state of every object it touches,
  expires after 30 minutes, and is decided once. A confirmation is refused to
  any session that is not a person's (an agent token, MCP, a Telegram turn),
  to another person, after expiry, with arguments other than the ones shown,
  and when an object changed since the proposal. The database enforces the
  person, the once, the expiry and the fixed arguments itself (a trigger and
  column privileges), and writes every proposer column from the inserting
  session: its kind, its token, and the assistant identity behind that
  token, which the page shows. No MCP tool confirms, and the confirmation
  routes are `HUMAN_ONLY`; what that does not yet make true is the first of
  the limits below.
- Every operation declared `HUMAN_ONLY` is such a proposal on MCP unless it
  is declared `only="rest"`, and it names the objects it touches
  (`operations.Target`). The registry refuses at import an act whose
  arguments name an object (a `uuid`, optional or in a list) that is not a
  target, so no object reaches the page as a bare id or escapes the state
  comparison. Proposing costs the scope
  `person:propose`, which no other key implies: an assistant granted
  `tasks:write` does not reach it. The 29 acts so exposed are the 17
  registry operations declared `HUMAN_ONLY` (deciding and revoking a
  decision about tasks, resolving an escalation, a task's budget and
  threshold, approving, rejecting and removing generated text and facts,
  deciding and reopening a proposal, accepting, rejecting and recording the
  showing of a link proposal, choosing a reference's target, reverting a
  delegated decision) and 12 acts that were hand-written tools and are now
  registry operations: accepting and rejecting a suggestion, the five
  workflow writers, pausing and resuming a timer, correcting and deleting a
  time entry, and the GDPR erasure of a note. `confirmation_status` reads
  where a proposal stands. The person still does every one of them directly
  in the web app, over REST, and some from a terminal unlocked with
  `mycelium auth unlock` (ADR-0084).
- What an agent does on a person's behalf stays a tool: carrying out a
  person's written decision (`accept_suggestion_on_decision`,
  `garden_review_approve_on_decision`, a close citing `task_decisions`).
- A model on stdio has no credential of its own, so it opens no worker,
  takes, renews and gives back no task, and starts and stops no timer
  (`worker.needs_credential`, `task.lease.needs_worker`,
  `time.worker_required`): a close from stdio passes the rule of ADR-0102
  only as a Telegram turn does, which is never. The stdio entry point does
  not list those tools (`tool_scopes.NEEDS_OWN_CREDENTIAL`). An agent
  that does task work connects over HTTP at `/mcp` with an agent token, as
  the refusal of an agent token on stdio already told it. The stdio
  instructions and `whoami`'s pointers say so, and name none of those
  tools.

**Consequences.**

- A person who asks a model for one of these acts gets a link, and one
  confirmation in the app per act. Before, over stdio, the model did it as
  the person, unseen; over HTTP it was refused.
- A model that loops on proposals fills the person's list, not the
  workspace: nothing runs, and each proposal expires. The person hears of
  at most ten an hour per channel and workspace: the count and the send
  hold a lock per person and channel to the end of the transaction, so
  proposals made together do not each count below the cap.
- A suggestion written over stdio is a model's: an agent accepts it only on
  a person's comment (the amendment of 2026-11-26 asks every write to the
  suggestion to be the person's own).
- The evaluation harness's person approves, rejects and erases through the
  operation the REST route runs, in a session opened as the person's own,
  not through a proposal; their reads still go through the stdio path, which
  reads what the person reads.

**Limits.**

- **Open: a model on stdio holds a credential the web app accepts as the
  person's.** The token stdio is started with is the person's session JWT,
  the same kind the web app sends, and the model passes it on every call.
  Measured on 2.6 at e67cb8cd: a proposal made over stdio and then `POST
  /confirmations/confirm` with that token, as the workspace owner, answer
  200 confirmed; and the same token calls the act's REST route directly
  (`POST /tasks/budget`, 200) with no proposal at all. So the confirmation is
  out of band only for a model that does not use the token outside stdio.
  Closing it means stdio stops taking a person's session token and takes a
  credential of its own that the REST surface refuses; that changes how a
  person starts stdio, and is the person's to decide.
- `NEEDS_OWN_CREDENTIAL` is written by hand. A test calls each of its tools
  over stdio and fails on one that is not refused; a new tool bound to the
  caller's own worker that nobody adds there is listed on stdio and refused
  on every call.
- The terminal a person unlocks (ADR-0084) still opens a person's session,
  and a model that reads its file, or types into its pane, acts as the
  person. That path is ADR-0112's, proposed and not decided here.
- The state of an object is its `version` where its table keeps one, else a
  hash of the whole row. A change to a row that the act does not read still
  refuses the confirmation: the person proposes again. The objects an act
  reaches through another (a workflow's states through the workflow) are
  not compared one by one.
- The page names the proposer by the credential: an assistant's handle, an
  agent token's name, or "a model connected over MCP stdio with your
  session". It cannot say which model, or whether the person asked.
