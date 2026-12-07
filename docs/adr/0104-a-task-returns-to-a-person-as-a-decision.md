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

**Four reasons, typed in the server.**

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
  take, and when a person sets a budget at or below the spend. A renewal,
  or a holder taking again what it holds, that would hold the task past
  its budget in seconds (the other possessions' seconds and this one's to
  the new deadline) is not granted: the possession ends there and the task
  escalates. The refusal is the lease returned released, not an error, so
  the escalation is written in the same transaction; an error would roll it
  back. The second verification found that a holder renewing forever never
  ended a possession, and its seconds were never counted.
- `scope`: `tasks.escalate`, the agent's own call with reason `scope` (cut,
  split or drop) or `spec`. It ends the caller's possession.

**An agent that escalates writes a proposal.** On the send-back that
escalates, `report.proposal` is required of a model and refused on any
other move (`task.escalation_invalid`), so a proposal is never silently
dropped. `tasks.escalate` requires one. A threshold crossed by a person's
move or an expiry carries none; its detail says what was measured.

**While a task waits, no model moves it, takes it, is handed it, deletes,
archives or restores it, or moves it to another project.** One rule,
`escalations.assert_not_waiting`, asked by every door that does one of
those: `tasks.set_state`, `task_leases.acquire`, `tasks._set` (delete,
archive, restore) and `tag_assignment.set_structural` (a change of project,
which may bring another workflow, another state and another threshold); it
refuses a model with `task.escalated`, and `task_leases.pull` skips the
task for everyone. Giving a project another workflow, or making another
workflow the default, was already a person's act. The second verification
found that a model could delete a waiting task, taking it and its
escalation out of the person's sight, or move it to a project whose
workflow moved its state. A person and the system are not stopped: the
person is who it waits for.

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
deleting, archiving and rehoming the task included, contains at most as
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
- A take is granted for one lease period without looking ahead: the
  budget in seconds can be overrun by at most that period, after which the
  renewal is refused. A take refused for a spent budget rolls back the
  escalation with it; the sweep, ending the possession that spent it, writes
  it.
- An agent that splits a task by creating new ones, without dropping this
  one, is not detected; `scope` is the agent's to raise.
