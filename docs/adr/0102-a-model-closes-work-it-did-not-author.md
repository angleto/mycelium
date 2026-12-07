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
at the take for the reason ADR-0072 reads the station flag at entry).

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

A worker is an **author** of the round if it handed the task into the
station it is in, or if it held a lease on the task in this round outside a
station, or if a lease a model's credential took in this round outside a
station with no worker, before the refusal above, was taken for the same
**principal** as the worker: the identity the lease recorded
(`task_leases.holder_identity_id`) is the one the worker was opened as
(`agent_workers.opened_by_identity_id`). The principal is the assistant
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
settings every app session arms), and the worker and the principal, which
only the service knows and passes for that task and that write
(`task_leases.arm_move`). The principal (`task_leases.mover_principal`) is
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
its scope and a trigger on `agent_tokens` (migration 0063). The seventh
verification of task b871a510 found its owner could rotate it a secret,
widen its scope and assign it work. Read from the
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
check. Such a round (`task_leases.round_needs_person`) is refused to every
model at the close with its own answer, `task.close_needs_person`; the
queue skips it; the check's record lists no author and says the authors are
not known (`task_verifications.authors_known`); and when the task reaches a
checking station the person is told by an escalation with reason
`unattributed` (ADR-0104), which stops no model: one may still check the
work and send it back.

`task_leases.round_author` is that predicate, one SQL clause. The close and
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
the workspace that holds the work, so not itself in a state that closes
work asking for anything but the check; two tasks closed as each other's
duplicate left the work in neither, found by the verification of this
decision; the original's state is read with both rows locked in the order
of their ids, since two concurrent closes each read the other still open),
or `person_decision` (a comment written by a person, by the
proof of ADR-0066: a user identity as author, every write of it from a
person's credential, the author a member, and about this task). A comment
is about the task when it is written on the task, or names the task with
`@` in its own text as it reads at the close (ADR-0096: a bare code or a
chip is not naming it; the text is read by the extractor and resolver the
projection of references uses). A block quote in the comment is not its
own text: the lines a quote spans, as the web renders the comment
(CommonMark with GFM footnotes, `md_anchor.parse_rendered`: inside a list
item, nested, continued lazily), are left out before the `@` is looked
for, because a person answering an agent quotes the agent's question, and
an `@` there names what the agent asked about. A list or a heading right
after a quote is not in it. Nor is a footnote: every definition is left
out whole, referenced or not, whatever its label
(`md_anchor.footnote_definition_lines`), because the renderers do not agree
on which they show (the web pairs `[^A]` with `[^a]`, the server's parser
does not, seventh verification) and a decision has to be read the same
everywhere; it is written in the body. Any other comment is refused
(`decision_not_about_the_task`), a comment on a note that names the task
included. The verification of this decision closed a task as `wontfix`
citing "ok, thanks" on an unrelated one; the second and third closed one
citing a person's "ok" on a note an agent named the task in, after the
comment or in a transaction the person's could not see. A comment does not
record what its author read, so nothing outside the person's own words
says the person decided about the task. The activity row of the move
names the comment and the version read at the close
(`decision_comment_id`, `decision_comment_version`), not its text: the
comment may live in another project, and its words would reach whoever
reads this task. Migration 0060 sets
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
  task outside a station since the last reopen).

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
- One written decision closes several tasks only by naming each of them
  with `@` in the comment itself, outside a quote.
- The server does not read what a decision says. A comment about the task
  is accepted whether it says to drop the task or to keep it ("no, keep
  @abcd1234" closes it as `wontfix` all the same): telling a decision from
  its refusal is reading natural language, which this guard does not do.
  The record names the comment and the version read, so whoever reads the
  close can see which it was, and the person can reopen the task.
- A note is not accepted as a person's decision, and neither is a comment
  for what the note it is on says: there is no proof that a note was
  written by a person in the sense ADR-0066 gives a comment, nor of what a
  person read when commenting.
- Leases a model took with no worker before this release stay on record
  and are read by principal: a person whose CLI login and assistant both
  hold such work cannot have either check that round. Nobody holds such a
  lease now; a model of its principal gives it back with any of its
  tokens, and renewing it or moving the task under it answers
  `task.lease.needs_worker`, which says to take the task again with a
  worker. Acquiring it again under a worker replaces it.
- Moves made before this release were not recorded by principal: the
  rounds in progress at the deploy are read from their leases only.
- Runs started before migration 0063 are given the principal they would
  have had: the task's assistant, or the workspace's runtime. A workspace
  with no owner gets no runtime, and its unassigned runs, if any, act for
  nobody: their rounds are a person's to close.
- A decision written only in a footnote is not read as one: the server
  leaves every footnote out, also where the web would show it.
- Migration 0060's downgrade keeps the arcs and the rewritten descriptions:
  removing an arc a task may have crossed would break its history.
