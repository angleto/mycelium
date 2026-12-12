# ADR-0113: A state says whether work has started, and no model starts a held-back task

Status: Accepted (2026-12-08, by Angelo on note b09cffb0, section 5; task
47f6a1d0, project mycelium, branch 2.6; migration 0088).
Relates to: [ADR-0004](0004-deterministic-scheduler.md) (the dependency types),
[ADR-0104](0104-a-task-returns-to-a-person-as-a-decision.md) (refusals to a
model held in the database), [ADR-0063](0063-possession-is-not-state.md)
(holding is not starting), [ADR-0052](0052-workflow-interchange-document.md)
(the workflow document, which carries the new flag).

## Context

Readiness (`services/readiness.py`) says when a dependency holds a task
back: a finish-to-start predecessor not finished, a start-to-start one not
started. Mycelium read "not started" as "in the workflow's initial state",
in the two places where it decides something:

- the pull applied the readiness gate only when it pulled from the initial
  state;
- the start-to-start predicate counted a predecessor as started once it had
  left the initial state.

A gate between specification and implementation is a state after the
initial one: `ready`, where a person has approved the specification and
nobody has started the work. With the old reading, a runner pulling from
`ready` took a task whose predecessor was unfinished, and moving a
predecessor from `todo` to `ready` released its start-to-start successors.

And the gate lived only in the pull. `set_state` did not ask about
readiness, so a model could start a held-back task by acquiring it by id
and moving it into work, with or without `ready`.

## Decision

**A workflow state says whether a task in it has been started:
`workflow_states.awaits_start`.** It is what readiness reads, never
`is_initial`, which keeps meaning only where a task is born (task creation,
recurrence, calendar imports, and the fallback of realignment). Two rules,
in the service (`workflow._awaits_start`, each refusal naming the state) and
in the schema (CHECK constraints):

- the initial state always awaits a start: a task born started would release
  its start-to-start successors;
- a state that awaits a start never closes the work: entering it would end
  work never started, and realignment, which falls back to the initial
  state, could close work.

Left out by an editor, the flag follows `is_initial` for a new state and is
kept for an existing one. The migration sets it equal to `is_initial`, so
every workflow behaves as before until a person marks a state.

**No model starts a task a dependency holds back.** A task is in work in a
state that neither awaits a start nor is terminal. A model starts a task in
either of two ways:

- it moves the task into work from a state out of work, one that awaits a
  start or a terminal one. A terminal state counts because a model would
  otherwise start in two moves: into a terminal state that does not close
  work (admitted, dropping is not starting), then back into work (second
  verification of task 47f6a1d0);
- it writes the task's start time (`tasks.actual_start`) while the task is
  out of work. The start-to-start predicate reads that write as a start, so
  it released the task's start-to-start successors while the task itself
  was still held back.

The rule is the trigger `tasks_start_guard` on `tasks.state_id` and
`tasks.actual_start`, as the rules of ADR-0104 are triggers, so it holds
for every door that writes either:

- `set_state` called directly;
- the pull with `transition_to`, which calls it;
- the Telegram turn and `agent_run`, which call it;
- `realign_state`, which does not;
- the schedule writers and the timer, which write the start time;
- a door written later.

**Nor does a model end a hold on a task that has not started.** Removing
or changing the dependency, deleting the predecessor, or moving it into a
terminal state that does not close work each made the task no longer held
back, and a model then started it (second verification of task 47f6a1d0).
Angelo chose to close these rather than narrow the claim: ending a hold is
a person's decision, and an agent escalates it. Two triggers of the same
migration hold it, on `task_dependencies` and on the predecessor's
`deleted_at` and `state_id`, with the refusal `task.hold.release` naming
the successors. A predecessor that closes its work is finished, which is
what the hold waits for, and the close guard judges that move. A
successor already in work is not held by anything a release could end.

The fourth verification found three more releases, and they are closed
the same way:

- **A successor in the bin still counts as held.** When the guards skipped
  it, a model put the successor in the bin, removed its edge or deleted its
  predecessor, restored it and started it. While a held successor is in the
  bin, a model leaves its edge and its predecessor alone.
- **A hard delete of the predecessor is judged at the commit.** The edge
  goes in the predecessor's cascade, after the row, so the edge's trigger
  can no longer see whether the predecessor had finished. A trigger notes
  the successors the predecessor holds back before the row goes, and a
  constraint trigger deferred to the commit refuses if one of them still
  exists. A delete that takes both ends, emptying the bin or purging a
  project, releases nothing that survives, whatever order the rows go in.

`readiness.assert_may_start` gives the readable answer first, beside
`escalations.assert_not_waiting`. The refusal is `task.held_back`, and it
names the predecessors.

What stays admitted:

- **A person.** A person is not stopped, as in ADR-0104.
- **Holding a task.** Holding is not starting (ADR-0063), so `acquire` does
  not ask.
- **A move into a terminal state.** Dropping a task is not starting it, and
  closing one is the close guard's question (ADR-0102).
- **A move between two states of work.** The task was started already.

A checking station neither awaits a start nor is terminal, so a model
cannot pass a held-back task straight to verification either.

**The pull applies the gate from every state that awaits a start.**

**Realignment matches a state of the same name only when the flag agrees.**
Otherwise a task in a `ready` that awaits a start would land in a
same-named working state of the other workflow, started by a change of
configuration. The constraint is added to the existing one (realignment
never enters a closing state from one that is not), not substituted for it.

## Theory

`theory/Pull.sym`, checked by `theory/check.sh` in CI:

- `AWAITS_NEVER_CLOSES`: in a workflow that validation admits, no state both
  awaits a start and closes work, and the initial state closes nothing.
- `REALIGN_KEEPS_WAITING`: a realignment never starts a task.
- `START_RESPECTS_READY`: through every door, a model that starts a task
  starts one that no dependency holds back. The doors are enumerated as a
  datatype, and each door's admission is the check as the code makes it
  (the service's early answer, the pull's filter, the trigger).
- `STAMP_RESPECTS_READY`: a model writes the start time of a task out of
  work only when nothing holds it back.
- `RELEASE_IS_A_PERSONS`: a model does not end a hold on a task out of
  work, in the bin or not.
- `NEVER_STARTED`: a whole run of a model's moves, stamps, releases, and
  deletes and restores of the task, on a held-back task, from a state out
  of work with no start time, ends out of work with no start time. A
  statement about one write could not see the start in two moves, nor the
  start after a release, nor the release while the task sits in the bin.
- `PULL_RESPECTS_READY`: a pull from a state that awaits a start hands out
  only a ready task.
- `PULL_ON_INITIAL_BREAKS`: the counterexample to the old reading.

`Ready.sym` is parametric in the predicate "has not started" (`iq`), so its
theorems hold of the new reading with no second copy.
`core/tests/test_awaits_start.py` names each theorem in the test that
exercises it.

## Consequences

- A workflow can hold a `ready` between `todo` and work. Runners pull only
  from it, and readiness stays a gate for agents.
- A model's start of a held-back task is refused at every door, where
  before it was refused only by the pull.
- Every surface that shows or edits a state carries the flag: REST, MCP,
  the workflow document and the web editor.
- The default workflow a new workspace is born with marks its initial
  state (`create_default_workflow`, redefined by 0088).

## Alternatives rejected

- **`ready` as the initial state.** Tasks would be born ready, which
  removes the gate.
- **Readiness as a tag on tasks in `todo`.** `task_pull` filters on one tag,
  the project's.
- **The gate only in `set_state`.** Each verification of ADR-0104 found a
  door that did not ask. The trigger is what every door reaches.
- **Deriving the flag from names.** A workflow calls its states what it
  likes.

## Limits

- **A terminal a person unlocked counts as the person.** `mycelium auth
  unlock` gives the terminal the person's session, and a person is not
  stopped by this gate, so a model driving that terminal starts a held-back
  task. ADR-0112 reserves some of a person's acts to their passkey; a start
  is not one of them. MCP over stdio is not this case: it carries an agent
  token and is a model (task 6568cd4d).
- **The trigger's predicate is `readiness.holds_back` written again in
  SQL.** `test_start_guard_agrees_with_readiness` keeps the two equal over
  every dependency type and predecessor state, and it is the only thing
  that does.
- **A failed check still returns to the initial state.** Returning to the
  station the work was started from is task 45c0988c.
