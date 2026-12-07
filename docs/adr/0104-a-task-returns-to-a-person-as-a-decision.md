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
(`detail`), who raised it, and the person's resolution. At most one is open
per task (a partial unique index); a second reason found meanwhile is
appended to the open one's detail.

**Five reasons, typed in the server.** The first four stop the models;
the fifth only tells the person.

- `rounds`: the send-backs from a checking station (rows of
  `task_verifications` with outcome `todo`) since the task last came back
  reach `workflow_defs.escalate_after_failures` (3 by default, at least 1,
  set by a person who administers the workflow, exported and imported with
  it). Counted from the latest resolution of an escalation of any reason
  (or, while one is open, from its raising), so a resolved task starts
  again.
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
  `theory/Escalate.sym` proves the overrun zero (`NO_OVERRUN`). A person is
  not bound by the budget, which bounds the agents.
- `scope`: `tasks.escalate`, the agent's own call with reason `scope` (cut,
  split or drop) or `spec`. It ends the caller's possession.
- `unattributed`: the task sits in a checking station in a round a model
  worked in whose principal nobody could name, so no model may close it
  (ADR-0102, `escalations.sync_unattributed`). It stops no move: the
  models may still check the work and send it back, and the triggers and
  `escalations.waiting` leave it out. Nobody resolves it: it is open
  exactly while the task is in such a station in such a round, and ends
  with the round, when a person closes the task or the task leaves the
  station, whoever moves it, a person's edit making the state a plain one
  included (`workflow.update_workflow`). A person asking to resolve it is
  refused (`ends_with_the_round`). Found by the sixth verification of
  tasks b871a510 and f17b0650: such a task sat in the station, handed to
  no checker, and nothing told the person.

**An escalation is one reason.** Several may be open together, at most one
per task and reason (`uq_task_escalations_open` on `task_id` and `reason`,
migration 0062), and resolving one leaves the others open: the person
answers one question at a time, naming the reason (`tasks.resolve_escalation`
takes `reason`, which may be left out when only one is open; with several
open and none named the call is refused, `reason_ambiguous`). A reason
raised again while open is the same escalation. A task waits while any
reason that stops the models is open. The seventh verification of task
f17b0650 found one escalation per task, replaced by the next reason: a
reason that stops the models took the place of `unattributed`, and once
the person resolved it nothing open told them the round was theirs to
close. `theory/Escalate.sym` proves that no resolution of another reason
hides such a round (`ROUND_STAYS_IN_FRONT_OF_THE_PERSON`).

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
an open escalation of a reason that stops the models and the session's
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

- Tokens and credits are what the holders report (ADR-0103); an agent that
  reports nothing spends nothing in this count. Seconds are measured.
- The overrun is zero against the budget a take or a renewal was granted
  under: a person lowering the budget does not shorten a possession already
  granted; its next renewal is refused.
- A take refused for a spent budget rolls back the escalation with it,
  like any refusal; the sweep, ending the possession that spent it, writes
  it. A possession the sweep ends is counted to the sweep, not to its
  deadline, so the spend it records can exceed what was held.
- The rule is as good as the caller's class. The MCP stdio transport opens
  its sessions as a person (`human_api` with no subject), though a model
  chooses every call made through it, and so does a terminal unlocked with
  a person's session (ADR-0084): writes through either are not refused.
- An agent that splits a task by creating new ones, without dropping this
  one, is not detected; `scope` is the agent's to raise.
