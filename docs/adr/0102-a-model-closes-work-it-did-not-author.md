# ADR-0102: A model closes work it did not author, unless a person is its verifier

Status: Accepted (2026-12-07, by Angelo on note e36ebfd8; task b871a510,
project mycelium, branch 2.6; migration 0060). Amends
[ADR-0072](0072-a-model-declares-work-done-only-as-the-checker.md), rules 2
and 3 of its guard.
Relates to: [ADR-0063](0063-possession-is-not-state.md) (the lease and the
worker), [ADR-0066](0066-a-person-decides-an-agent-carries-it-out.md) (who wrote a
comment), [ADR-0068](0068-one-operation-registry-for-rest-and-mcp.md) (one
operation on every surface).

## Context

ADR-0072 let a model close a task only when another worker had handed it
into a checking station. On 2026-12-06 the workspace this was built for had
24 tasks in `verify`. The rule could close few of them, for reasons that
were not about who did the work:

- A task a person moved into `verify` records no handoff, so no model could
  ever close it, even one that never touched it.
- A worker that pulled a queued task, did the work and moved it to `verify`
  handed it over itself and was refused, which was right; but a worker that
  did the work in `in_progress` under a lease, released, and let a third
  worker hand it in was accepted, because only the last handoff was read.
- From `verify` there was no arc to `wontfix` or `duplicated`. Both close
  work, so a model reaches them only from a station, and the arcs that
  existed left `todo` and `in_progress`, which are not. A model could not
  record a duplicate it had found, nor carry out a person's written decision
  to drop a task: the 37 tasks of route 1deaeb80 waited on one such
  decision.
- Nothing said that a person wanted to check a task themselves. The
  assignee is not that: 4 of the 24 had the person as assignee, inherited
  from the work.

## Decision

**Authorship is the round's, not the last handoff's.** A round is the work
since the task last reopened. `tasks.work_round` counts reopens: a move out
of a terminal or `closes_work` state into one that is neither (`reopens()`
in `services/tasks.py`, used by `set_state` and by `realign_state`). Every
lease records the round it was taken in (`task_leases.work_round`) and
whether its state was a station when taken (`task_leases.in_station`, read
at the take for the reason ADR-0072 reads the station flag at entry), and
its insert writes the same into `task_moves` as a `take` (trigger
`trg_task_leases_record_take`, migration 0063).

**A model holds a task only under its own worker.** Every write that gives
a lease a deadline, a take or an extension, is admitted by one function
(`task_leases._admit`, asked by `acquire`, `pull` and `renew`; the insert
and the extension take their deadline from what it grants), and it refuses
a model that names no worker (`task.lease.needs_worker`). A model holds a
lease only when it names the worker that took it (`Holder.holds` compares
the worker, never the user alone), so an agent token of a person does not
renew, take again or move under the person's lease: the fourth
verification of this decision renewed a person's lease with the person's
agent token and worked under it, and no record named that work. A
person's own session still takes without a worker, and holds what it took
so. Work done with no worker belongs to no session, and the three
verifications of this decision each escaped the rule that tried to bind
such work to a credential: by working with no worker and closing under a
new one, by rotating an assistant's secret, by reissuing a person's CLI
login.

A worker is an **author** of the round if it handed the task, in this
round, into the station it is in, or if it held a lease on the task in this
round outside a station, or if a lease a model's credential took in this
round outside a station with no worker, before the refusal above, was taken
for the same **principal** as the worker: the identity the lease recorded
(`task_leases.holder_identity_id`) is the one the worker was opened as
(`agent_workers.opened_by_identity_id`). Each of these facts is a row of
`task_moves`, which the application may insert and read and never update
nor delete (below, the boundary): a `take` for each lease, written by its
insert; a `handoff` for each time a holder passed the task into a station,
in the round the task enters; and the moves. The author predicate reads
nothing else but the task's round and state, and is monotone in those
rows. The round is the application's to write, so a trigger holds it for
every session (`tasks_round_only_on_reopen`, migration 0063): it moves by
one, and only in the write that reopens the task as `reopens()` defines
it, out of a terminal or `closes_work` state into one that is neither, and
every reopen moves it; the eleventh verification moved it by one UPDATE
and the author closed its own work. The state changes only by a move,
which the database records whoever makes it. So no write takes an author
away. Until the tenth verification the handoff was a column of the task
(`tasks.handed_over_by_worker_id`) and the leases were read where the
application updates them: from a model's session, one UPDATE of the column
and two DELETEs, of the leases and of the moves, erased an author, which
then closed its own work. The principal is the assistant
for an assistant's tokens and the person for any other token, so a token
rotated, revoked or reissued is the same principal, and every session of
that assistant or person is an author of that round: the work cannot be
told apart by session once it was done with none. A person's own lease
carries no token and makes no worker an author.

**A move is work as much as a lease.** A model can move a task it does not
hold: a dispatched run and a Telegram turn present no token, so they are
not asked for a lease, and the fifth verification of this decision had one
of them move the task into the station and the same principal close it.
Every change of state is recorded by the database (`task_moves`,
migration 0060; trigger `trg_tasks_record_move`, migration 0063), so a path
written later records its moves too: the round it was made in, whether the
state it left was a station then, the caller's class (from the session
settings every app session arms), the worker of the call (`app.current_worker`,
migration 0084, docs/adr/0115), and the principal, which only the service
knows and passes for that task and that write (`task_leases.arm_move`). The principal (`task_leases.mover_principal`) is
the assistant's identity for an assistant's token, the person's for any
other token and for a Telegram turn, and for a dispatched run the one fixed
when it started (`agent_runs.principal_identity_id`, `agent_runtime.
start_run`): the assistant the task was assigned to, or, for a task bound to
none (the scheduler's ordinary dispatch of an `llm_agent` task, ADR-0028),
the workspace's own runtime, an assistant with no scope and no token
created once per workspace (`identities.workspace_runtime`). Nothing outside
the server acts as it: no door gives it a token, a scope or a task, and no
listing or picker offers it (`identities.refuse_workspace_runtime`, called
by `ai_assistants.rotate_secret`, `update_assistant` and the binding of an
assignee or a participant); the database holds the same line, a CHECK on
its scope and a trigger on `agent_tokens` (migration 0063), and a trigger
on deleting it refuses any session that names a caller, a person and the
system included: the runtime goes only with its workspace, or with its
owner when a person or the system deletes them, never by a model. The
migrations, which name no caller, are not judged. The seventh
verification of task b871a510 found its owner could rotate it a secret,
widen its scope and assign it work; the ninth, that any session could
delete it. Read from the
run, so a reassignment after the move does not change whose work it was.
The worker a move names is checked to be the caller's own and open, whether
or not agents must hold what they move. A model's move out of a state that
is not a station makes an author of its worker, or, with no worker, of
every worker of its principal. A person's move is the person's work and
makes no worker an author. The activity log was not enough: it has the
caller's kind and subject, not the principal, the round, nor the station
flag as it was at the move.

**Work nobody can be named for is a person's to close.** A model whose
principal the server cannot name (a run nothing started, a write that
armed nothing, a credential kind with no identity) makes no worker an
author, since its work cannot be told apart from anybody's: the fifth
correction made every worker of the workspace its author instead, and the
sixth verification found the consequences, a checker that never saw the
task told it had authored it, the task handed to no checker by the queue,
nothing telling the person, and every worker recorded as an author of the
check. Such a round (`authorship.round_needs_person`) is refused to every
model at the close with its own answer, `task.close_needs_person`; the
queue skips it; the check's record lists no author and says the authors are
not known (`task_verifications.authors_known`); in any state but one that
closes the work it is on the list of what waits for the person (ADR-0104,
`tasks.waiting_for_person`), and no model deletes, archives, closes or
reopens it. A model may still check the work and send it back.

`authorship.round_author` is that predicate, one SQL clause. The close and
the station queue of `pull` both use it, so a worker is not offered work it
could not close.

**The guard, `task_leases.assert_may_close`, for a model:**

1. a live lease held by the worker it names (unchanged);
2. the task is in a checking station (unchanged);
3. the task has no person as verifier (new, below);
4. the worker is not an author of the round (replaces "never handed it
   over" and "handed in by another worker");
5. the evidence the target state asks for (new, below).

A person and the system are asked nothing, but evidence they name is still
validated, so a wrong `duplicate_of` is refused for everybody.

**What a closing state asks: `workflow_states.close_evidence`.** An
attribute of the state, not of its name: `check` (nothing beyond the
guard), `duplicate_of` (the task this one duplicates: another live task of
the workspace that holds the work, so not archived (out of every view that
lists work, the web's picker of the original included) and not itself in a state that closes
work asking for anything but the check; two tasks closed as each other's
duplicate left the work in neither, found by the verification of this
decision; the original's state is read with both rows locked in the order
of their ids, since two concurrent closes each read the other still open),
or `person_decision` (a decision a person recorded about this task). A
person's decision is an act, not a text: `person_decisions` holds who
decided (the person's identity), the kind (`wontfix`), a reason the person
writes, and when; `person_decision_tasks` lists the tasks it is about, one
act for as many tasks as the person selects (at most 200). A person records
it through the operation `tasks.decide`: REST `POST /tasks/decisions`, the
MCP tool `task_decide` (reserved to a person: a model calling it is
refused, `task.decision_person_only`), the CLI (`mycelium task decide
wontfix <id...> -m <reason>`) and the web (on the task's page, and on a
selection of tasks). A person who decides and closes the tasks themselves
does both as one act, `tasks.decide_and_close` (REST `POST
/tasks/decisions/close`, the CLI `mycelium task decide ... --close-into
<state>`, the web's "decide and close"; the MCP tool
`task_decide_and_close` proposes it for the person to confirm,
docs/adr/0066): the decision and each task's move citing it are written in one
transaction, and a refused move rolls back the decision with it. Made as
two requests, a refused close left a decision the person had not meant to
stand alone, which an agent could later close the task on. The service refuses any caller but one the server
classes as a person speaking for themselves (`human_api` with no subject:
not an agent's token, not a person relayed through Telegram; see Limits
for what that class cannot tell apart), and the database refuses it too: a
trigger on each table
admits a row only when the decider is the identity of the person the
session acts for (`caller_person_identity`, read from
`app.current_actor_kind` and `app.current_user`), the tasks only together
with their decision in the same transaction and workspace, and the
application role may insert but neither delete either table nor update any
column but the revocation. A model that writes a decision by SQL is refused
as one that asks the operation.

A decision is about the round each task was in when the person decided:
`person_decision_tasks.work_round` is the round the service read, and the
database refuses the row if the task has left that round since
(`task.decision_round_changed`, 409): a reopen committed between the read
and the insert starts work the person had not seen, and the ninth
correction, which had the database write the task's current round over
the one named, moved the decision onto it (tenth verification). A reopen
starts a new
round (`tasks.work_round`), and a decision of an earlier round closes
nothing in it: the ninth verification of this decision found a `wontfix`
decision outliving the person's reopen of the task, so the work the person
had asked for again could be closed on the words that had dropped it. A
person may revoke a decision once, through `tasks.revoke_decision` (REST
`POST /tasks/decisions/revoke`, the MCP tool `task_revoke_decision`, the
CLI `mycelium task revoke-decision <id>`, the web on the task's page):
reserved to a person as deciding is, by the service and by the database (a
trigger on `person_decisions` admits only the setting of `revoked_at`,
dates it with the transaction and records the person whose session writes
it, and refuses a second revocation or its undoing). A revoked decision
closes nothing.

A model closing a task as `wontfix` names the decision (`decision_id`);
the server checks that it exists in the workspace, is of kind `wontfix`,
was decided by a person, is not revoked, lists this task, and was taken in
the round the task is in now (`decision_not_found`,
`decision_of_another_kind`, `decision_not_a_persons`, `decision_revoked`,
`decision_not_about_the_task`, `decision_of_another_round`). `Close.sym`
models the evidence: a model's close on a decision is taken only on a live
decision of the current round, a reopen retires every earlier decision,
and a revocation is never undone (`theory/README.md`, slice 4).

**While a decision stands, the task is not worked** (2026-12-25, task
76a015d2). It stands while a person is on record for it, it is not revoked and
the task is in the round it was taken in (`person_decisions.stands`, which the
close reads too: once the account that decided is deleted, nothing says that a
person did, and the task is worked like any other). Until then it was read
only at the close. A task decided on 10 December and left in `todo` was taken for work
eight times and checked seven, and in none of the fifteen takes was the
decision told; on 22 December its person was asked whether to give it a sixth
round, in a question that did not say they had already decided. Two answers
were weighed: to show the decision, or to refuse the take.

- *A model's take for work is refused* (`task.decided_against`, 409, with
  the decision and the person's words), by `task_leases._insert_lease`,
  beside the rule that asks for a contract. Showing it alone leaves the task
  at the head of the queue, and every session that takes it spends a start
  to read that there is nothing to do.
- *Unless the take cites the decision* (`decision_id` on
  `POST /tasks/{id}/leases`, `task_lease_acquire`, `mycelium task take
  --decision`). A plain refusal would close the way out: from `todo` the
  default workflow reaches a checking station only through work, and only a
  checker there closes. The citation is checked as the close checks it.
- *Nobody is handed it.* The queue (`task_leases.takeable`) and the dispatch
  loop pass over it with the same clause (`person_decisions.decided`).
- *Whoever reads it reads the decision first*, in the person's words: the
  context of a take opens with it, before a send-back; the task carries it on
  REST, MCP, the CLI and the web (`decided_against`); a question opened on the
  task begins with it, whoever writes the question. A guest, who does not
  read decisions, is told that one stands and not why.

Not stopped: a person, whose decision it is; a take inside a checking
station, which is a check; a model that already held the task when the
decision was taken, which keeps the possession to write its handoff and reads
the decision in its next context. Nothing is recorded or revoked by any of
this, and who may do either is unchanged.

Until the eighth verification the decision was a person's comment, read
for the `@` naming the task in the person's own words, outside quotes and
footnotes. Each verification found another way the same words were read
otherwise: a quote, a list after a quote, a nested quote, a footnote whose
label the renderers paired differently. Reading what a person meant from
markdown cannot be made exact; recording that the person decided can. The
comment parsing, the quote and footnote readers and the `mdit-py-plugins`
dependency they needed are gone. The verification row and the activity
row of the move record `decision_id` and the identity of the person who
decided, not the reason: the decision may cover tasks of another project,
and its words would reach whoever reads this task. Migration 0060 sets
`duplicate_of` on `duplicated` and `person_decision` on `wontfix` in each
default workflow where they close work, and adds the arcs `verify→wontfix`
and `verify→duplicated` where `verify` is a station. Naming evidence the
target does not ask for, or naming it on a move that closes nothing, is
refused (`task.close_evidence_invalid`): a silently ignored id would read
as recorded. The close's activity row records what was named.

**A change of workflow never closes work.** Moving a task to another
project, or giving its project another workflow, puts it into the
counterpart state of the new workflow without a transition
(`tasks.realign_state`, `workflow.counterpart_state`). A state that does
not close work never maps to one that does: the task goes to the initial
state, or to the first state by order that does not close work when the
initial one does, and a workflow with none refuses the write. For every
caller, a person included. The fifth verification moved its own work to a
project whose workflow has a same-named `working` state that closes work,
and no close guard was asked. `theory/Close.sym` models it (`REALIGN`).

**The verifier: `tasks.verifier_id`.** An identity, nullable, distinct
from the assignee. Set through `tasks.set_verifier`, the operation
`tasks.set_verifier` on REST (`POST /tasks/verifier`), MCP
(`set_task_verifier`), the CLI (`mycelium task verifier`) and the task's
page. When it names a person, no model closes the task
(`task.close_verifier_is_person`). Rule 3 is the single place this
condition is read. A model may name a person (at the person's request) but
may not clear or replace one (`task.verifier_person_only`); an agent
verifier anyone may change. Empty means any non-author agent.

The descriptions of `verify`, `done`, `wontfix` and `duplicated` in each
default workflow are rewritten by the migration to say this, only where
they still open with the text the migration knows: a workspace that wrote
its own is left alone.

**The boundary: who acts, and what the database holds against whom.** A
model acts only through the server's surfaces: REST, MCP, the CLI, a
Telegram turn, a dispatched run. It never holds a connection to the
database. The session settings the server arms (`app.current_actor_kind`,
`app.current_actor_subject`, `app.current_user`, the move's worker and
principal) say who the server takes the caller to be; whoever runs SQL as
the application's role can arm any of them, a person's included. So two
lines are kept apart:

- by privilege and by invariants that read no setting, held against every
  session: `task_moves` is inserted and read, never updated nor deleted, by
  the application (migration 0060); `tasks.work_round` moves only with a
  reopen (migration 0063); `task_verifications` is inserted and read, with
  a reopen written once (migration 0063, ADR-0104); `task_leases` is never deleted by it, and
  updated only in the columns a renewal, a release and a reported cost
  write, forward only (migration 0063, below and ADR-0104); `person_decisions` and `person_decision_tasks` are
  inserted and read, with `revoked_at` the one column it may update, a
  revocation never undone, and a decision's round never rewritten
  (migration 0063); `task_escalations` as ADR-0104 says;
- by the settings, a second line against a bug of the server and not a
  bound on whoever runs SQL: that the decider of a decision or its
  revoker is the session's person (`caller_person_identity`), that a model
  neither moves nor hides a task waiting for a person nor resolves an
  escalation (`caller_is_model`), that the runtime is deleted only with its
  workspace, and who made a move.

The foreign keys' actions run as the owner of the table they write, so
the delete of a task, a worker, a state or a workspace still empties or
removes these rows (measured in `core/tests/test_round10_corrections.py`).
The tenth verification's erasures are refused with permission denied from
a model's settings and from a person's.

## Consequences

- A task a person put into `verify` is closable by an agent that did not
  work on it, which is most of the 24.
- A worker that takes a queued task, does it and closes it is refused,
  whichever path it took to the station.
- A reopen starts a new round: an earlier author may check the new work.
  A checker that rejects a task (moves it back) does not become an author
  of the next round by that move, because a lease held in a station does
  not count.
- The `exclude_own_handoffs` parameter of `pull` keeps its name and now
  excludes the round's authors, and only at a station.
- `theory/Close.sym` proves, for every configuration and every reachable
  situation, that a model's close is taken only from a station, with no
  person as verifier, by a worker that did none of the round's work and
  whose principal did none of it with no worker (work read as holding the
  task outside a station since the last reopen), and that the records it
  reads only grow (`STEP_GROWS`, `RUN_GROWS`), which the privilege on
  `task_moves` imposes.

## Alternatives rejected

- **The assignee as verifier.** It is the worker of the work as often as
  its checker; the measure above shows it.
- **A boolean "a person verifies" column.** It says who does not close
  without saying who does; the identity says both and is what the page
  shows.
- **Searching the lease history without a round.** A handoff before a
  reopen would make a worker an author of work it never saw.
- **Deriving the evidence from the state's name.** ADR-0072 refused that
  for `closes_work`; the same reasoning holds.

## Limits

- The same model behind two workers is two workers. The guard sees
  workers, not models; a session that opens a second worker to check its
  own work is not detected (asserted as a known limit by
  `test_the_same_model_behind_a_second_worker_is_not_seen`).
- Work done without a lease leaves no trace, so it makes nobody an author.
  ADR-0063 asks for the lease before the work; this rule inherits its
  coverage.
- A decision is not edited: a person who changes their mind revokes it,
  and may decide again. A revocation does not undo a close already made
  under the decision; the person reopens that task, which retires every
  decision about it. A decision nobody cited closes nothing by itself: the
  task stays open, out of the queue, until somebody takes it to its close.
- The server tells a person from a model by how the call arrives, and
  `human_api` with no subject is a person: the web, and a token or CLI
  login the person uses themselves. An MCP server over stdio started with
  the person's token was in that class until migration 0074, and is now a
  model (`human_stdio`, ADR-0066 amendment of 2026-12-08, task 6568cd4d).
  A CLI login left unlocked where a model runs commands still is: through
  that door a model is taken for the person, and can decide, revoke and
  close as the person (ADR-0112, proposed). The rule binds the models the
  server can tell apart; it does not make a person's credentials safe to
  hand to one.
- A comment or a note is not a person's decision, whatever it says. A
  person who wrote "drop @abcd1234" in a comment has to record the
  decision as well.
- Leases a model took with no worker before this release stay on record
  and are read by principal: a person whose CLI login and assistant both
  hold such work cannot have either check that round. Nobody holds such a
  lease now; a model of its principal gives it back with any of its
  tokens, and renewing it or moving the task under it answers
  `task.lease.needs_worker`, which says to take the task again with a
  worker. Acquiring it again under a worker replaces it.
- Moves made before this release were not recorded by principal: the
  rounds in progress at the deploy are read from the takes migration 0063
  writes for every lease on record, and from the handoff the task's column
  held, written as a `handoff` of the task's round.
- A handoff is read for every time, in the round, a worker passed the task
  into the station it is in, not only the last: a predicate that read "the
  last move" would let an appended row take an author away. A worker that
  handed the task into a station, saw it moved out and back by others in
  the same round, is still its author; it held the task in the round
  anyway, unless its own possession was in a station.
- Runs started before migration 0063 are given the principal they would
  have had: the task's assistant, or the workspace's runtime. A workspace
  with no owner gets no runtime, and its unassigned runs, if any, act for
  nobody: their rounds are a person's to close.
- Migration 0060's downgrade keeps the arcs and the rewritten descriptions:
  removing an arc a task may have crossed would break its history.
