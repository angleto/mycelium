# ADR-0104: A task returns to a person as a decision, on typed thresholds

Status: Accepted (2026-12-07, by Angelo on note e36ebfd8, section 3; task
f17b0650, project mycelium, branch 2.6; migration 0062).
Relates to: [ADR-0102](0102-a-model-closes-work-it-did-not-author.md) (who
closes from a station), [ADR-0103](0103-every-check-is-recorded-and-its-escapes-measured.md)
(the record of checks, whose send-backs and costs this counts),
[ADR-0063](0063-possession-is-not-state.md) (the lease).

## Context

With ADR-0102 an agent checks another agent's work and may send it back.
Nothing bounded the loop: a checker could send the work back and an author
redo it indefinitely, a task could cost any amount, and a check that found
the acceptance itself ambiguous had no way out but another round. The one
decision reserved to a person, cutting a task's scope, lived as a sentence
in the description of the Default workflow, which an agent reads or not.

## Decision

**An escalation is a mark on the task, not a workflow state** (table
`task_escalations`). The workflow is configuration: a state the server
moved tasks into would have to exist, under one name, in every workflow.
The mark carries the reason, the agent's proposal, what the server measured
(`detail`), who raised it, and the person's resolution.

**Four reasons, typed in the server.** Each stops the models.

- `rounds`: the send-backs from a checking station (rows of
  `task_verifications` with outcome `todo`) since the task last came back
  reach `workflow_defs.escalate_after_failures` (3 by default, from 1 to 100,
  set by a person who administers the workflow, exported and imported with
  it). Counted from the latest resolution of an escalation of any reason
  (or, while one is open, from its raising), so a resolved task starts
  again. Every exit from a checking station that closes nothing is a
  send-back, whoever makes it: a move back, and a change of project or
  of workflow that realigns the task out of the station
  (`tasks.realign_state`), recorded as a row with outcome `todo` and
  cause `realigned`, counted against the threshold of the workflow it
  leaves. No checker reports that cause (`cause_is_the_servers`). The
  eighth verification of task f17b0650 looped a task through a project
  whose workflow has no station: each lap left the station uncounted.
- `spec`: a send-back with cause `spec`, whatever the count.
- `budget`: `tasks.budget_tokens`, `budget_credits`, `budget_seconds`
  (NULL: no limit, set by a person only) reached by the sum over the task's
  possessions of the reported tokens and credits and the measured seconds,
  a possession still held counted up to now. Read after every move,
  release and expiry that ends a possession (the sweep included), at every
  take, and when a person sets a budget at or below the spend.

  **The budget in seconds is never overrun by a model.** Every write that
  gives a lease a deadline goes through one function
  (`task_leases._admit`), a take by `acquire` or by `pull` and an extension
  by `renew` or by `acquire` on a lease already held; the insert and the
  extension take their deadline only from what it grants. At a take it
  counts the spend, escalates a spent budget, and grants a model no more
  than min(requested, what the budget leaves) (`escalations.seconds_left`);
  at both it refuses a model a waiting task. A renewal by a model, or its
  taking again what it holds, that would hold the task past the budget (the other possessions' seconds and this one's
  to the new deadline) is refused: the possession ends there, the task
  escalates, and the caller gets a 409 `task.lease.budget_spent` with the
  `escalation_id`, on REST, MCP and the CLI. The end and the escalation
  are committed before the refusal is raised (`db.tenant_checkpoint`),
  because a refusal rolls back its transaction and these must outlive it;
  a savepoint nests in that same transaction and would not. The second
  verification found that a holder renewing forever was never counted; the
  third, that the renewal was answered 200 with a deadline in the future,
  that `pull` handed out a task `acquire` refused, and that a pull asking
  for a day was granted a day over a budget of minutes; the fourth, that
  `renew` extended a waiting task that `acquire` refused to extend.
  The seconds are summed to the microsecond and the sum rounded up to the
  whole second, once per count (`escalations.spent`,
  `renewal_over_budget`): rounded down, as they were until the second
  verification of task df71c84f, a take after 50.5 seconds spent of 120 was
  granted 70, and a renewal counted 300 + 160 of 300.5 + 160.5 against 460.
  `theory/Escalate.sym` proves the overrun zero (`NO_OVERRUN`), and
  `theory/Lease.sym` proves it of the lease rows. A person is
  not bound by the budget, which bounds the agents.
- `scope`: `tasks.escalate`, the agent's own call with reason `scope` (cut,
  split or drop) or `spec`. It ends the caller's possession.

**What waits for a person is read, not kept.** A task in a round a model
worked in whose principal nobody could name (ADR-0102,
`authorship.round_needs_person`) is closed by no model; the person has to
see it, in whatever state it is but one that closes the work (only a
person closes the work in such a round, so a task in such a state waits
for nobody). That is not an escalation and nothing stores it:
`escalations.waiting_for_a_person` lists every live task of the workspace
with an escalation open or in such a round, archived tasks included,
computed from the escalations and the moves each time it is read
(`tasks.waiting_for_person`: REST `GET /tasks/waiting-for-person`, MCP
`tasks_waiting_for_person`, the CLI `task waiting`, and the tasks page of
the web). It is read a page at a time, oldest task first (a task that
waits is never pushed off the first page by tasks that came to wait after
it), with `total`, the count over all pages, `next_cursor` for the next
page and `truncated` when there is one; the CLI prints the count and the
command for the next page, and the web shows the count and a button for
more. The eighth correction listed the round only while the task sat in a
checking station; the ninth verification found a model's move out of the
station taking it off the list, and the list unbounded. The task's own escalation state says it too
(`round_is_a_persons`). The sixth correction stored it as an escalation
with reason `unattributed`, kept in step with every move, edit of the
workflow, delete and restore; the seventh and eighth verifications each
found a write that left the row out of step (a restore, an edit of the
workflow while the task was deleted). A view has nothing to keep in step.
What could still take such a task from in front of the person is a
delete, an archive, a move into a state that closes the work, or a reopen
into a new round, and the trigger `tasks_waiting_guard` refuses each to a
model while the task is in such a round out of a state that closes the
work (`task_round_needs_person`); its refusal is
`task.close_needs_person`. A model's other moves keep the task in the
round, and the moves of a round are only ever added to.

Which rounds only a person may close is defined once, in the database
(migration 0075): the stored column `task_moves.needs_person` says it of a
move, the view `task_rounds_needing_person` lists the rounds that hold such
a move, through a partial index on `task_moves(org_id, task_id,
work_round)` restricted to them, and the trigger's function and the
services read that view. The list is two branches, the tasks with an open
escalation and the others in such a round, each read from its own side, so
what it costs follows the tasks that wait and the rounds that ever needed a
person, not the size of the workspace. Measured with EXPLAIN (ANALYZE,
BUFFERS), 120 tasks waiting, five moves a task: a page or the count took
about 50 ms at 2,000 tasks, 490 ms at 20,000 and 6.4 s at 200,000 when the
function was asked of every task (migration 0062), and 4 to 6 ms at each
size since, reading 1,500 to 2,300 buffers, the difference being the depth
of the indexes (task c3e6584f). The view is a query, so that it lists
every such task is the query's definition, tested
(`core/tests/test_round9_corrections.py`, and against migration 0062's
definition on generated workspaces, `core/tests/test_waiting_view_scale.py`),
not a theorem.
`theory/Escalate.sym` proves what the definition does not give: no step a
model can take, nor a restore, takes a task in the view out of it
(`HIDDEN_ONLY_BY_A_PERSON`), and no run of a model's steps, however long,
does (`ROUND_STAYS_IN_FRONT_OF_THE_PERSON`, over `VRUN`; the ninth
correction stated it as a tautology the run played no part in, and this
paragraph cited it as the proof of the view, tenth verification). Two of
its assumptions, that a model's move changes no recorded move and that
only a person's resolution closes a reason, are the database's privileges
(below), not the services' care.

**An escalation is one reason.** Several may be open together, at most one
per task and reason (`uq_task_escalations_open` on `task_id` and `reason`,
migration 0062), and resolving one leaves the others open: the person
answers one question at a time, naming the reason (`tasks.resolve_escalation`
takes `reason`, which may be left out when only one is open; with several
open and none named the call is refused, `reason_ambiguous`). A reason
raised again while open is the same escalation: the insert does nothing
on conflict with the open one and the open one is read back, so two
concurrent raises of one reason answer the same escalation and neither
fails (the eighth verification of task f17b0650 measured a 500 from the
unique index). A task waits while any reason is open. The seventh
verification of task f17b0650 found one escalation per task, replaced by
the next reason. `theory/Escalate.sym` proves that resolving one reason
leaves the others as they were (`RES_LEAVES_THE_OTHERS`).

**An agent that escalates writes a proposal.** On the send-back that
escalates, `report.proposal` is required of a model and refused on any
other move (`task.escalation_invalid`), so a proposal is never silently
dropped. `tasks.escalate` requires one. A threshold crossed by a person's
move or an expiry carries none; its detail says what was measured.

**While a task waits, no model moves it, takes it, extends a possession of
it, is handed it, deletes, archives or restores it, purges it, or moves it
to another project.** The rule is in the database: triggers on `tasks` (a
change of `state_id`, `deleted_at` or `is_archived`, and any delete), on
`task_tags` (adding, removing or re-pointing a project row) and on
`task_leases` (an insert, or an update that moves the deadline, changes the
holder or the task, or revives a released row; ending a possession is not
judged), migration 0062, refuse the write when the task has
an open escalation and the session's
caller is a model, read from the
settings every app session arms (`app.current_actor_kind`,
`app.current_actor_subject`) as `services.caller` reads them. A row
trigger fires on the rows a cascade touches, so the purge of a project or
a client is refused like a direct delete. Each verification found a door
the services' checks had missed (a soft delete and a change of project in
the second, the purge in the third, a renewal and a project row re-pointed
by an update in the fourth); the trigger is where every door ends.
Its refusal is mapped to `task.escalated` (409) for every caller
(`db._refusal_from_trigger`), and `escalations.assert_not_waiting` gives
the same answer earlier, before a take writes its lease or a move does its
work. `task_leases.pull` skips a waiting task for everyone. Giving a
project another workflow, or making another workflow the default, was
already a person's act. A person and the system are not stopped: the
person is who it waits for. A connection that arms no caller (a migration,
the owner's maintenance) is not judged.

**Only a person ends the wait.** `tasks.resolve_escalation` (a resolution
text) and `tasks.set_budget` are person-only operations: refused to any
credential carrying a scope list, and refused by the service to any caller
that is not a person. A person moving the task into a state that ends the
work resolves it too, the move recorded as the decision; any other move by
a person leaves it waiting.

**The boundary: what holds against whom.** A model acts only through the
server's surfaces (REST, MCP, the CLI, a Telegram turn, a dispatched run)
and never holds a connection to the database. The settings the triggers
above read are armed by the server; whoever runs SQL as the application's
role arms any of them, a person's included, so no trigger that asks
`caller_is_model` stops such a caller (tenth verification: from a model's
session the application role deleted the moves and resolved and deleted an
escalation). What the wait must withstand from every session is held by
privilege and by invariants that read no setting:

- `task_escalations` is inserted and read by the application, which may
  update only the three columns of a resolution and deletes nothing; a
  trigger refuses to undo, repeat, redate or reattribute a resolution and
  dates it by the database. A resolution names who resolved it; once
  resolved, only the foreign key emptying an identity that is gone changes
  it (requiring the resolver in the CHECK refused the delete of any
  identity that had resolved an escalation, measured in this correction);
- `task_moves`, from which a round only a person closes is read, is
  inserted and read only (ADR-0102);
- `task_leases`, from which the budget is summed, is never deleted by the
  application, which updates only the columns the code writes, measured:
  the deadline (a renewal), the release, the reported costs, the version
  and the timestamp. A trigger (`task_leases_only_forward`, migration
  0063) holds the rest against every session: a lease is born held and
  starts at the database's now; its task, its worker (but for the
  foreign key emptying a worker that is gone) and its start never change;
  a release is dated by the database's now and is never undone, rewritten
  or renewed; a cost is not negative and never goes down. So the spend a
  task's budget is read from only grows. A lease's user and state are
  emptied, not followed, when they are deleted (SET NULL): deleting a state
  no task is in, which a person's edit of the workflow does, took the
  possessions taken in it and their spend (eleventh verification);
- `task_verifications`, from which the send-backs are counted, is inserted
  and read; the application deletes none and updates only the three
  columns of a reopen (`verifications.mark_reopened`, measured), and a
  trigger (`task_verifications_reopened_once`) keeps the rest of the record
  as written, dates the reopen by the database and refuses to undo or
  rewrite it.

The foreign keys of the tables of evidence, each weighed against the
deletes a surface admits: the delete of a task and of a workspace take
their evidence with them, as declared. One more key cascades:
`person_decision_tasks.decision_id`, the tasks a decision is about, which
go with the decision; no surface deletes a decision (the application
inserts and revokes, migration 0063), so only the workspace's delete
reaches it. Every other key is SET NULL (a user, a state, a worker, an
identity, a decision named by a check), so the row stays and names nobody.

What a row of evidence is when it is written is the database's too, for
every session: the application's role inserts only the columns the code
names (measured, `INSERT_COLUMNS_WRITTEN` in migration 0063), and a
trigger before each insert dates the row by the database and writes it
open: an escalation unresolved, a check not reopened, a decision not
revoked, a move dated now, a lease held, taken now, in the task's round and
flagged by its state, with nothing reported. The twelfth verification
inserted an escalation already resolved in 2100, and the count of
send-backs, read since the latest resolution, never reached the
threshold.

A column the database writes is not the code's to write, and what the
server answers is what the database wrote: the code names none of the
columns these triggers date or derive (a lease's start, round and station
flag, a release, a resolution, a reopen, a revocation) and reads each back
from the row (RETURNING, or a refresh in the same transaction). The
possession's clock is the database's time of the transaction, the instant
the triggers write, so a deadline is the TTL granted counted from the
start recorded. The thirteenth verification found a lease answered with
the server's start and recorded with the database's.

What a key emptied leaves: a take or a lease with no worker
or principal makes no worker an author of a deleted worker's work, which
that worker can no longer close; a decision whose person is gone is no
person's decision, and closes nothing; a lease with no state or user is
spend all the same. Migration 0063's downgrade keeps the keys of a lease
SET NULL, so a lease whose state or user is gone is still on record, and
the takes its upgrade reads from the leases come back whole (measured).

What the settings hold is a second line against a bug of the server: the
waiting guard on `tasks`, `task_tags` and `task_leases`, and the refusal of
a resolution to a session armed as a model. The foreign keys' actions run
as the owner of the table they write, so the delete of a task or a
workspace still removes these rows.

Every rule is in `services/escalations.py`, served by REST
(`GET /tasks/escalations`, `POST /tasks/escalate`,
`/tasks/escalation/resolve`, `/tasks/budget`, `/tasks/escalation-threshold`),
MCP (tools of the same names), the CLI (`task escalation`, `escalate`,
`resolve`, `budget`, `to --proposal`, `workflow threshold`) and the task
page.

The count starts again when a person resolves the escalation, not when it
is raised: a send-back a person makes while the task waits is theirs to
weigh before deciding. `theory/Escalate.sym` proves that in every reachable
situation a task that does not wait has counted fewer send-backs than the
highest threshold a person set, and that a run of agent moves alone, its
deleting, archiving, purging and rehoming the task included, contains at most as
many send-backs as that leaves before an escalation stops it.

## Consequences

- An agent loop on one task is bounded by the task's budget, by the first
  check that blames the specification, and by the threshold of its
  workflow; an agent that moves a task that does not wait to a project
  whose workflow has a higher threshold runs under that one, so the bound
  that holds whatever agents do is the highest threshold a person set
  (at most 100).
- Dropping or cutting a task is an agent's proposal, never its act.
- A resolution does not change the budget: a person who wants the agents
  to carry on past a spent budget raises it, or the next possession that
  ends escalates again.

## Alternatives rejected

- **A workflow state `waiting`.** It would need the same name in every
  workflow, and a person's other moves would have to know to leave it.
- **The threshold in a prompt or the handbook.** An agent can argue past a
  sentence; the server's count it cannot.
- **Counting send-backs per round.** A reopen starts a round, and a loop
  that reopens would never reach the threshold.

## Limits

- Tokens and credits are what the holders report (ADR-0103); seconds are
  measured. An agent whose possession ends with nothing reported leaves the
  spend unknown, or partial beside others that did, never zero
  (`escalations.Spend`, task dbd0d3df). The limit is then answered
  `unknown`, which no surface shows as kept, and so it is while an agent
  still holds the task, which reports as it ends. The task does not come
  back for it, because nothing says the limit was reached; the sum reported
  reaching it alone does return the task. The end of an agent's possession,
  whatever ended it, records `budget_unknown` in the activity log, read by
  week with `scripts/perf/unknown_budgets.sql` until the cost is measured
  (task a52e1fdf). A person's possession spends no tokens, leaves nothing
  unknown and records nothing: the database writes on the lease whether a
  model took it (`task_leases.by_model`, migration 0134), since its worker's
  row can go and a person can have one. For the leases older than that
  column it reads the takes the database had recorded (`task_moves`); those
  before migration 0063 were themselves read off the lease, and a person who
  took a task under a worker then is counted as an agent.
- The overrun is zero against the budget a take or a renewal was granted
  under: a person lowering the budget does not shorten a possession already
  granted; its next renewal is refused.
- The spend rounded up refuses a model's take, and escalates, up to a
  second before the budget is spent to the microsecond, and grants up to a
  second less than it leaves. A renewal is not affected: the budget is
  whole seconds, so the rounded sum is within it exactly when the sum is.
- A take refused for a spent budget rolls back the escalation with it,
  like any refusal; the sweep, ending the possession that spent it, writes
  it. A possession the sweep ends is counted to the sweep, not to its
  deadline, so the spend it records can exceed what was held.
- The rule is as good as the caller's class. The MCP stdio transport is a
  model since migration 0074 (ADR-0066 amendment of 2026-12-08). A
  terminal unlocked with a person's session (ADR-0084) is still a person,
  and a model that reaches it is not refused (ADR-0112, proposed).
- An agent that splits a task by creating new ones, without dropping this
  one, is not detected; `scope` is the agent's to raise.
- The list of what waits for a person reads every round of the workspace
  that ever held a move of an unattributed model, the rounds a task has
  left included: a partial index cannot see which round a task is in now.
  A workspace whose history holds many such rounds pays for them; on the
  bench, 400 such rounds for 100 tasks waiting by round cost about 400
  index lookups.

## Amendment (2026-12-13, task 1aa26d26): a decision waiting for a person reaches them, with two deadlines

Accepted by Angelo on 13 December 2026 (escalation 62c01b65 on task 1aa26d26,
specification in Mycelium note 87dc2b6e): "può andare bene quello che hai
proposto ma il secondo destinatario non penso sia utile". Migrations 0090
and 0091.

Until now an escalation was written and waited to be read: nothing told the
person. A confirmation was announced when proposed (ADR-0066 amendment), and
nothing else was.

1. **An escalation tells the task's owner when it opens**, on every channel
   that reaches them (ADR-0082), with the reason, the agent's proposal (its
   first 600 characters; the whole of it is on the task) and the link. Not
   when the owner opened it by their own act. The message is linked to the
   task, so a task closed before it is sent drops it.
2. **Two deadlines, both to the same person.** An escalation open for
   `escalation_at_risk_hours` of its task's workflow (24 by default) tells
   the owner it is at risk; open for `escalation_overdue_hours` (72), that
   the decision is late. A confirmation still pending past half its life
   tells the person it will expire; its second deadline is its expiry,
   which it already had. There is no second recipient: Angelo decided that
   one is not wanted, and that a second recipient, if ever, is not chosen
   by role.
3. **A deadline never decides.** It queues a message and nothing else: an
   escalation past both deadlines is still open, a confirmation at risk is
   still pending. The tests assert both.
4. **The deadlines are the workflow's**, beside `escalate_after_failures`,
   set by an admin and a person (`tasks.set_escalation_deadlines`, proposed
   over MCP like the threshold), carried by the workflow's document, and
   bounded: 1 to 720 hours for the first, more than the first and at most
   2160 for the second.
5. **A session waiting for its person tells them once per wait, when they
   are away**, and not at the change itself: a session reports `your_turn`
   at the end of every turn and `blocked` at every permission prompt, and
   the person at the keyboard answers most of them in seconds. The
   specification said "at the change of state"; Angelo chose this design
   over a fixed delay on the same day ("andrei con il better design, non
   con la cosa più comoda", comment f114d725 on the task). "Away" is the
   best evidence the server has:
   - the host says so: Claude Code's `idle_prompt`, about a minute after a
     turn ends with nothing typed, which the hook sends as `person_idle` on
     the wait it already reported (`agent_sessions.person_idle_at`, cleared
     when the attention changes; migration 0091);
   - a session `blocked` for a minute: Claude Code reports a permission
     prompt only after about six seconds without typing, and says nothing
     later while it stays open;
   - a session waiting five minutes with no signal: a host that sends none,
     or a signal lost on the way.

   A wait the person marked seen after it began is not told. A person
   silences one session (`sessions.mute`) or chooses, per workspace, which
   waiting sessions are told to them, all, only the blocked, or none
   (`sessions.set_alerts`); both are their acts, proposed over MCP, and
   neither changes what the sessions page lists. A wait older than a day is
   not announced. The worker looks every 20 seconds, so a blocked session
   is told within about 80 seconds of its prompt.
6. **One place sends** every message of this family (`person_notify`): the
   same cap of ten an hour per person, channel and kind that confirmations
   had, the same per-key dedupe, a lock per person, channel and kind. The
   worker's pass (`decision_deadlines`) reads shared rows, so any replica
   may run it and two running together send each message once.
7. **Waiting costs nothing.** A task that waits for a person holds no lease
   (the holder's `escalate` releases it, and no model takes it while it
   waits), so the wait consumes neither a lease's TTL nor the task's budget
   of seconds. This was already true; a test now names it.

Not here: when the person saw the message (`seen_at`) and a decision
"ignored" are task f180a4bb; a possession that writes nothing is task
1d684424.

## Amendment (2026-12-14, task bbc79ac7): while a task waits, a model writes nothing on it but comments

Decided by Angelo on 12 December 2026, in session, after the adversarial
attack on option 1 of F2 of task 6568cd4d. Migration 0093.

**Context.** The rule above holds the acts that take a waiting task out of
the person's hands, and nothing of its content. Measured on 2.6, round 6 of
task 6568cd4d: an agent escalated with reason `scope`, proposal "drop it",
then PATCHed the description of the waiting task and was answered 200. With
reasons `scope` and `spec`, the question the person is asked is about the
description and the acceptance, so the agent could ask whether to cut the
task and cut it in the meantime.

**Decision.** While an escalation of the task is open, a model's write on
its content is refused with `task.escalated` (409), and its comment is not:
the comment is how the agent answers the person. The content is

- the row of `tasks`, compared whole but for `version`, `updated_at` and
  `actual_start` (the marker a time entry stamps), so a column added later
  is held without anyone listing it;
- its checklist, every tag (no longer only the project), its
  collaborators;
- its dependencies with the task at either end, a cascade from a model's
  hard delete of the other end included.

The rule is in the database, as the rest of this record's (triggers of
migration 0093). The services do not ask first: the trigger's refusal is
mapped to the same `task.escalated` for every caller
(`db._refusal_from_trigger`), so a check in each service would be a second
copy of the rule giving the same answer. A person and the system are not
judged: a scope or spec escalation is resolved by the person editing the
task, from the web app or an unlocked terminal, with no second step
(ADR-0112). theory/Escalate.sym, `CONTENT_HELD_WHILE_WAITING`.

**Alternatives rejected.**

- *Listing the columns a model may not write* (the shape of the task's
  first specification). A column added later would be open until someone
  listed it, which is the door-by-door failure every verification of task
  f17b0650 found. The agent frameworks this was compared with hold a paused
  run's whole state until the pause is answered; this holds the whole row in
  the store, where it binds every writer and not only the run that paused.
- *A check in each service door in front of the trigger.* Measured: with the
  trigger's refusal mapped, the readable answer is the same with and without
  it; removing the mapping turns the REST test red, removing a service check
  would turn nothing red.
- *Confirming the person's edits with a step-up*, as the task's
  specification asked. The passkey was withdrawn on 12 December 2026
  (ADR-0112): the person's session is the person.

**Consequences and limits.**

- A model may no longer clean up a waiting task's tags, checklist or
  dependencies; it comments and the person decides.
- A model deleting a tag, or a task related to a waiting one, is refused
  through the cascade, though it did not aim at the waiting task.
- Attachments, links to notes and between tasks, reminders and the time a
  model records stay open: they add evidence or bookkeeping and do not
  change what the task asks.
- The rule is as good as the caller's class, as above.

## Amendment (2026-12-14, task bbc79ac7, round 2): a model neither splits a waiting task nor reschedules it

Decided by Angelo on 14 December 2026 (escalation a097b446 on the task,
"scelgo la 1, fai un secondo round"). Migration 0095.

**Context.** The verification of the amendment above found four writes a
model still made on a task with an open escalation, each admitted on 2.6
at d37414b1: it created a child under the task, moved another task under
it, made it recurring and pinned a participant on it. A child is how a task
is split here, so a model could still ask the person whether to split the
task and split it in the meantime.

**Decision.** The content of a waiting task also holds

- **its children**: a model's write is refused when it changes which live
  tasks (`deleted_at` NULL) have the waiting task as their parent. That is
  a child created under it, a task moved in or out, a child put in the bin,
  restored or deleted. The trigger on `tasks` now also fires on INSERT.
  Work on a child itself stays open: the child is a task of its own, and
  only its membership is what the person decides on;
- **the rule of its recurrence**: inserting or deleting it, and changing
  its frequency, interval, end or task, or reactivating it;
- **its participants**, as its collaborators.

**Alternatives rejected.**

- *Holding the recurrence row whole*, as the task's row is held. A spawn
  advances the template's `next_run`, stamps `last_spawned_at` and ends the
  recurrence past its `until`. A model's spawn of every due recurrence
  would then fail on one waiting template, or skip it and spawn its
  occurrence again at every sweep. So the schedule a spawn moves stays
  open, and `next_run` only moves forward.
- *Not spawning the occurrences of a waiting template.* An occurrence is a
  new task, not a child and not a run of the waiting one, and the person
  asked about one task, not about the series. Stopping the series is the
  person's act (`active`), which a model cannot undo while the task waits.

**Limits.** A model may still postpone the next occurrence of a waiting
recurring task, by moving `next_run` forward without a spawn: the database
cannot tell that write from a spawn's. An occurrence copies the waiting
task's content as it stands.

## Amendment (2026-12-15, task 564847f4): the proposal and the resolution are a decision request

[ADR-0122](0122-a-question-to-a-person-is-a-record-answered-from-any-interface.md)
and its second amendment replace the free text of an escalation:

- `report.proposal`, the `proposal` column and `escalate_task(proposal)`
  become a decision request (`report.request`, `escalate_task(request)`).
  The request holds the context, the question, the options with their
  consequences, and the recommendation.
- When the server raises the escalation itself (a spent budget, send-backs
  past the threshold on a person's move or a realignment), it writes the
  request from its catalogue. A request is never missing.
- The `resolution` column and `tasks.resolve_escalation` are removed, and
  with them the binding by task and reason. The person answers the request
  (`decisions.answer`). The answer closes the escalation through a trigger,
  and nothing else does.
- A person's move into a state that ends the work still decides. It is
  recorded as the answer of every open request, `answered_via` `move`,
  naming the state. It is no longer recorded as the text "moved to ...".
- The CLI's `tasks resolve` is removed; the terminal answers through the
  `decision` commands of task 62cd3c0e. `tasks escalate` and `tasks to`
  take the request's parts (`--context`, `--question`, `--option`,
  `--recommend`, `--why`).

## Amendment (2026-12-21, task 8559f395): a session tells its person once per wait of the person

**Context.** Point 5 of the amendment of 2026-12-13 counted a wait from
`attention_since`, which moves at the end of every turn of the agent. A
background task's completion, a subagent's hand-back and a compaction each
end one, so a session the person had not touched began wait after wait:
session 1f240187 sent 13 messages on 14 December 2026, 2 of them after a
prompt of the person. The message named the session by the host's UUID
(1,244 of 1,256 sessions had no other name), and its link opened the whole
sessions list. Measured on Claude Code 2.1.353: a background task's
notification fires the prompt hook as a prompt of the person does, with no
field telling the two apart, and the transcript holds the prompt's origin
only after that hook has run.

**Decision.**
1. A wait of the person runs from one of their acts on the session to the
   next (`agent_sessions.person_acted_at`, migration 0114): their prompt, a
   message from the page, the session marked seen, opening it from a
   message's link. It is told once; a `blocked` inside it is told once
   more. The opening stands for the first act.
2. The host says when the person prompted. The Claude Code hook reads, at
   the end of a turn or at a permission prompt, the last prompt whose
   transcript origin is the person's and sends its time
   (`person_prompt_at`); it says at the opening that it does
   (`person_prompts_reported`), or by sending that time in a report, and the
   server then takes a prompt as the person's only through it. Every other host's prompts count as the
   person's, as before. A time ahead of the server's clock counts as now.
3. A start that continues the conversation (`resume` or `compact` of a
   session still open) keeps the attention and the time it entered it.
4. The message names the session by the host's name for it when there is
   one, then project and machine, says what it asks (the task its workers
   hold, or the question of the agent's last answer, at most 200
   characters) and links to `/sessions?workspace=…&session=<id>`. The app
   opens every link that names a workspace in that workspace, before any
   page reads, and drops the name from the address, so the person can then
   pick another. The page brings the row into view and marks it seen through its own
   authenticated call, never through the link's GET.

**Consequences.** Replaying the rule on one machine's transcripts from 7 to
20 December 2026, interactive sessions only: 788 messages where the old key
sent 2,161. A person who reads a message and does nothing else has acted
only if they open it from the link or mark it seen.

**Alternatives rejected.** Telling a background notification by the text
of its prompt (`<task-notification>`): a wording the host may change, and a
person may paste. Reading the origin when the prompt hook runs: the entry
is not written yet (0 of 4 in a synchronous and an asynchronous hook).

**Limits.** The origin fields of the transcript are not documented. A
release that drops them, or changes their shape, is read as one without
origins: its last prompt is taken for the person's, which repeats the old
behaviour and never misses a prompt of the person. Granting a permission at
the terminal is not seen as an act, so a second `blocked` inside the same
wait is not told. The person's prompt is looked for in the last 64 MiB of
the transcript: a turn that writes more than that after it begins no wait.
At the upgrade the key of a message changes form, so a session already
waiting can be told once more. Being at the computer in another session or
in the web app is not seen here; that is task 002af8bc.
