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

## Amendment (2026-12-08, task 6568cd4d, rewritten 2026-12-09 and 2026-12-11): no MCP caller is the person

The amendment of 2026-11-13 left one door open, and said so: a person's
session reached everything "on REST or on the stdio transport". On stdio the
person's session token was an argument the MCP client passed on every call,
and the client is a model: it chooses each call, and nothing on the transport
shows the person chose it. The session was opened as `human_api` with no
subject, a person, so through stdio a model decided that tasks would not be
done, revoked decisions, resolved escalations, approved generated text and
closed work without the check of ADR-0102, as the person; and the database's
own guard on a task waiting for a person (`caller_is_model()`) let it write.

The first form of this amendment (2026-12-08) kept the person's token on
stdio and opened its sessions as `human_stdio`, a model holding a person's
token. Its verification measured what that left (2.6 at e67cb8cd): the token
the model held was the one the web app accepts as the person's, so the model
confirmed its own proposal (`POST /confirmations/confirm`, 200) and did the
person's act directly (`POST /tasks/budget`, 200). The person decided on
2026-12-09 that stdio stops taking a person's token. The second
verification measured what the second form left (2.6 at b44ec976): stdio
still ran the tools in-process, so the process the model's client starts
held the database credential, and with it a model set the session's actor
kind to a person's, decided its own proposal and wrote the act directly.
The person decided on 2026-12-11 (2bd90419) that stdio becomes a client of
the server ([ADR-0117](0117-stdio-is-a-client-of-the-server.md)). This text
is the amendment as it stands.

**Decision.**

- stdio authenticates as HTTP does, with an agent token, and with nothing
  else, and reaches the tools through the server (ADR-0117). The process a
  model's client starts is a bridge: it reads the server's registry address
  (`MYCELIUM_MCP_URL`) and an agent token (`MYCELIUM_MCP_AGENT_TOKEN`), the
  two values the web app's connection snippet sets, holds no database
  credential and refuses to start with one, and forwards every call to
  `/mcp/registry`. There every request runs as that token: the bearer
  middleware publishes it as the caller (`server.acting_as`, as for the
  gateway), authenticated on each request so a revoked token stops working
  at once, and the gateway's scope gate comes before the tool
  (`server.scope_refusal`, one gate for both transports, which stdio lacked
  since task f34a0292). It lists only the tools that scope permits, as the
  gateway's search does, and its instructions name only those. No tool
  argument authenticates: `token` and `org_id` are left out of what stdio
  shows a client and passed empty, a call that passes a token is refused
  with what to configure instead (`auth.stdio_agent_token`), and a tool
  function called with no caller published refuses too.
- So every MCP session is `mcp_token`, on either transport: a model's to
  every guard, in the service and in the database. On stdio it writes as the
  worker it opened, as on HTTP (ADR-0115). The kind `human_stdio` stays in
  the schema and in `services.caller`, in the mediated class, for the rows
  written under it between the two forms of this amendment; no session opens
  it any more. Migration 0074 computes a caller's class in SQL in one
  function, `caller_class()`, which `caller_is_model()` and the two recorders
  of `task_moves` ask; a test compares it with `classify` on every kind the
  CHECK admits.
- No MCP caller is known to be the person: both transports accept only an
  agent token, whatever flow issued it, a person's OAuth consent included.
  Yet the caller may be the person, asking through a model, or an agent on
  its own, and the server cannot tell which. So an act reserved to a person
  is, on MCP, a proposal: its tool keeps the act's name and arguments,
  writes the act down for the person (`person_confirmations`, migration
  0077) and answers `pending` with a link. The person reads the act on that
  page, every argument the act runs with named in words (an argument is left
  out only when it is not given, never because it is false, zero or empty,
  and empty text is shown quoted, `""`) and every object by its title, an
  object named inside an argument's items too, with who proposed it, and confirms it in
  their own session; the operation runs then, as the person's act, and the
  row and the activity log keep the proposer. A proposal is bound to the
  person whose credential made it and to its workspace, carries the digest
  of its arguments and the state of every object it touches, expires after
  30 minutes, and is decided once. A confirmation is refused to any session
  that is not a person's (an agent token, MCP, a Telegram turn), to another
  person, after expiry, with arguments other than the ones shown, and when
  an object changed since the proposal. The database enforces the person,
  the once, the expiry and the fixed arguments itself (a trigger and column
  privileges), and writes every proposer column from the inserting session:
  its kind, its token, and the assistant identity behind that token, which
  the page shows. The channel the model cannot reach is the person's own
  session: no MCP tool confirms, the confirmation routes are `HUMAN_ONLY`,
  and the agent token a model holds is refused on every route reserved to a
  person (`agent.person_only`), the confirmation and the act itself
  included.
- Every operation declared `HUMAN_ONLY` is such a proposal on MCP unless it
  is declared `only="rest"`, and it names the objects it touches
  (`operations.Target`). The registry refuses at import an act whose
  arguments name an object (a `uuid`, optional, in a list, or in a model an
  argument holds, as `states.id` in `workflows.update`) that is not a
  target, so no object reaches the page as a bare id or escapes the state
  comparison. Proposing costs the scope `person:propose`, which no other key
  implies: an assistant granted `tasks:write` does not reach it. The acts so
  exposed are the registry operations declared `HUMAN_ONLY` (deciding and
  revoking a decision about tasks, resolving an escalation, a task's budget
  and threshold, approving, rejecting and removing generated text and facts,
  deciding and reopening a proposal, accepting, rejecting and recording the
  showing of a link proposal, choosing a reference's target, reverting a
  delegated decision, accepting and rejecting a suggestion, the workflow
  writers, pausing and resuming a timer, correcting and deleting a time
  entry, and the GDPR erasure of a note); a test keeps the list and the
  registry equal. `confirmation_status` reads where a proposal stands. The
  person still does every one of them directly in the web app, over REST,
  and some from a terminal unlocked with `mycelium auth unlock` (ADR-0084).
- What an agent does on a person's behalf stays a tool: carrying out a
  person's written decision (`accept_suggestion_on_decision`,
  `garden_review_approve_on_decision`, a close citing `task_decisions`).

**Consequences.**

- A person who asks a model for one of these acts gets a link, and one
  confirmation in the app per act. Before, over stdio, the model did it as
  the person, unseen; over HTTP it was refused.
- A model on stdio opens a worker, takes tasks and drives its own timer, as
  over HTTP: it has a credential of its own. The person who used stdio with
  their session token sets the snippet's two values in the client's
  configuration instead (the web app's snippet, task 7272ab25): the registry
  address and an agent token. stdio runs from any checkout with no `.env`,
  and needs the server reachable (ADR-0117).
- A model that loops on proposals fills the person's list, not the
  workspace: nothing runs, and each proposal expires. The person hears of
  at most ten an hour per channel and workspace: the count and the send
  hold a lock per person and channel to the end of the transaction, so
  proposals made together do not each count below the cap.
- A suggestion written over MCP is a model's: an agent accepts it only on a
  person's comment (the amendment of 2026-11-26 asks every write to the
  suggestion to be the person's own).
- The evaluation harness's person approves, rejects and erases through the
  operation the REST route runs, in a session opened as the person's own,
  not through a proposal; their reads go through MCP with a principal, as
  every MCP caller's.

**Limits.**

- The terminal a person unlocks (ADR-0084) opens a person's session, and
  a model that reads its file, or types into its pane, acts as the person.
  ADR-0112 keeps it so and names the machine as the defence: the agent's
  harness denies the read.
- A model on the same machine that reads the person's web session from the
  browser's storage holds a person's token; nothing here defends against
  it, and the operating system's boundary between the model and the
  person's files is what does (ADR-0112).
- The state of an object is its `version` where its table keeps one, else a
  hash of the whole row. A change to a row that the act does not read still
  refuses the confirmation: the person proposes again. An object the act
  names by id is compared, inside an argument's items too (a workflow's
  states, `states.id`); one it reaches only through another without naming
  it (a workflow's transitions) is not compared one by one.
- Whoever holds the API's own database credential can open a session that
  claims to be a person's: the database trusts the session settings of its
  application role. No process a model's client starts holds it
  (ADR-0117); the server's deployment does, and that limit is a task of its
  own.
- The page names the proposer by the credential: an assistant's handle, or
  an agent token's name. It cannot say which model, or whether the person
  asked.

## Amendment (2026-12-15, task 564847f4): a confirmation is a decision request about an act

[ADR-0122](0122-a-question-to-a-person-is-a-record-answered-from-any-interface.md),
second amendment, makes the act a model proposes over MCP a decision request.

What is kept:

- The property this record's earlier amendment decided: no MCP caller is the
  person, and the act runs as the person's, from their own session.
- The checks before the act runs: the digest of the arguments shown, the
  state of the objects it touches, and the 30 minutes.

What changes:

- `person_confirmations` is migrated into `decision_requests` (subject
  `act`) and dropped (migration 0097).
- The request's options are Confirm, an act option, and Decline.
- The executor is `services/person_acts.run`, shared with every act option
  of any request.
- The call over MCP answers `decision_id` and `decision_url` in place of
  `confirmation_id` and `confirm_url`.
- `confirmation_status` becomes `decision_status`.
- The REST routes `/confirmations/...` become `/decisions`,
  `/decisions/{id}` and `/decisions/answer`.
- The page is `/decisions/<id>`.

## Amendment (2026-12-16, task 8a7df3a9): the comment a decision was carried out on is a record

Once an agent carries out a person's decision written in a comment, that
comment is the record of what was decided, and nobody rewrites or deletes it:
not its author, not the author's agents, not an admin
(`annotation.decision_record`). Restoring a deleted one stays allowed; purge,
the erasure reserved to a person admin, removes it.

**Decision.** Whether a comment is a record is one fact stored on the comment,
`comments.decision_recorded_at` (migration 0101), written by every path that
carries out a decision cited by a comment (`annotations.record_decision`):
accepting a suggestion here, and approving or rejecting a generated node on a
decision (`garden_review.approve_node_on_decision`,
`reject_node_on_decision`). `annotations.ChangeRights` reads it, for the gate
and for the `can_change` every surface reports. The database keeps the first
value once set.

The mark is written through the version funnel, on the version of the comment
the decision was checked on, and moves that version. An edit that read the
comment before the mark is refused as stale instead of rewriting the record,
and a decision whose comment was edited after its check fails and rolls back
the act it carried out (both orders measured at 492361c2, where the edit
applied or the act went through on a text the record no longer held). Two
decisions carried out at once on one comment conflict, and the second is
retried.

**Rejected.** Reading the fact back from the citing side, as the first version
of the guard did from a suggestion's `decision_comment_id`: a garden decision is
cited only on its audit row and bus event, so a comment a node was approved on
stayed editable (measured at 92b3ee70). A table of citations was rejected too:
it would repeat which decision a comment records, which the suggestion row and
the audit row already hold, while the guard needs only whether.

**Limits.** The database keeps the mark but does not itself refuse a rewrite of
a record's body; the refusal is the service's, the one gate every surface
reaches.
