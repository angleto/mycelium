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
  it). Counted from the last escalation of any reason, so a resolved task
  starts again.
- `spec`: a send-back with cause `spec`, whatever the count.
- `budget`: `tasks.budget_tokens`, `budget_credits`, `budget_seconds`
  (NULL: no limit, set by a person only) reached by the sum over the task's
  ended possessions of the reported tokens and credits and the measured
  seconds. Read after every move and explicit release that ends one, and
  when a person sets a budget at or below the spend.
- `scope`: `tasks.escalate`, the agent's own call with reason `scope` (cut,
  split or drop) or `spec`. It ends the caller's possession.

**An agent that escalates writes a proposal.** On the send-back that
escalates, `report.proposal` is required of a model and refused on any
other move (`task.escalation_invalid`), so a proposal is never silently
dropped. `tasks.escalate` requires one. A threshold crossed by a person's
move or an expiry carries none; its detail says what was measured.

**While a task waits, no model moves it, takes it or is handed it.**
`tasks.set_state` and `task_leases.acquire` refuse a model
(`task.escalated`); `task_leases.pull` skips the task for everyone. A
person and the system are not stopped: the person is who it waits for.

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
threshold, and that a run of agent moves alone contains at most as many
send-backs as the threshold leaves before an escalation stops it.

## Consequences

- An agent loop on one task is bounded by the workflow's threshold, by the
  task's budget, and by the first check that blames the specification.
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
- **Live possessions in the spend.** The time of a possession still held
  grows with the clock, so the check would have to run on every read; it
  runs when the possession ends instead.

## Limits

- Tokens and credits are what the holders report (ADR-0103); an agent that
  reports nothing spends nothing in this count. Seconds are measured.
- A possession is counted when it ends: a task held past its budget is
  returned when it is moved or released, not while it is held.
- An agent that splits a task by creating new ones, without dropping this
  one, is not detected; `scope` is the agent's to raise.
