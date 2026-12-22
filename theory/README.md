# The core theory of Mycelium

What a task, a note and the relations between them are, and how they evolve,
written as definitions in [Symbolum](https://github.com/angleto/symbolum) and
checked by it. The point is to know by theorem what the system can and cannot
reach, rather than to find out by using it.

## How it is built

A theory is a transition system defined in the proof language, with no axiom
of its own:

- the state of the system is a datatype;
- each operation is a relation between the state before and the state after,
  whose precondition is the rule the code enforces;
- a property is an invariant, proved for one step of each operation and then,
  by induction over any sequence of operations from creation, for every
  situation the system can reach.

The configuration of a workspace (its workflows, their states and
transitions) is never fixed: it is universally quantified in every claim, so
a theorem holds for every configuration.

Since nothing is asserted, a theorem's price is only Symbolum's three
foundational axioms (`ETA`, `INFINITY`, `SELECT`) and the library facts it
names. That is checked: `check.sh` prints the price of each theorem.

A theorem holds of the model. That the code does what the model says is a
separate claim, and the table under each slice gives the line of the code
each operation was read from. The operations are atomic steps, so a theorem
about every reachable state says nothing about two operations interleaved or
one that fails halfway. Where an interleaving matters it is modelled on its
own, as slice 2 does for two additions that check the same graph.

## Checking

```sh
export SYMBOLUM_HOME=$(theory/fetch.sh ~/.cache/symbolum)   # the pinned release, verified
theory/check.sh                                             # every theorem, with its price
```

The release is pinned, with its digest, in `symbolum.pin`. CI runs the same
two lines (`.github/workflows/theory.yml`), on every push that touches
`theory/` and as a job of every release. A document written in forms a later
Symbolum introduced moves the pin in the same commit.

A theorem holds of the model; whether the code does what the model says is
for the tests. The last column of each table names the tests that exercise
the row's operation, and a test there that covers a step lemma (a name
ending in _KEEPS or _GROWS) names the lemma in its docstring, with the break
of the code it was seen failing under. `theory/untested.sh`, the first step
of the theory job, fails when a theorem cited here is named by no test, and
when a row citing a step lemma names no test, a test that does not exist, or
only tests that do not name the lemma.

For writing proofs, `theory/warm.py serve` keeps one checker alive and
`theory/warm.py check FILE` answers in seconds; see its docstring.

## Slice 1: a task's state and its workflow (`Workflow.sym`)

Invariant: the state of a task belongs to the workflow of its project.

| operation | code (2.6) | the invariant | test |
|---|---|---|---|
| create | `services/tasks.py:287-288`, `:379` | holds (`CREATE_OK`) | `test_task_workflow_realign.py::test_a_task_is_created_in_the_initial_state_of_its_projects_workflow` |
| set the state | `services/tasks.py:1517-1522` | kept (`SETSTATE_KEEPS`) | `test_task_workflow_realign.py::test_set_state_refuses_a_state_of_another_workflow` |
| move to another project, before task e052b320 | `services/tag_assignment.py`, `move_to_project` | **broken** (`MOVE_BREAKS`) | |
| give the project another workflow, before task e052b320 | `services/workflow.py`, `set_project_workflow` | **broken** (`SETPWF_BREAKS`) | |
| both, and a new default workflow, since task e052b320 | `services/tag_assignment.py:278`, `services/workflow.py:435`, `:657` | kept (`FSTEP_KEEPS`) | `test_task_workflow_realign.py::test_a_task_moved_to_a_project_with_another_workflow_can_still_move`, `test_task_workflow_realign.py::test_a_project_given_another_workflow_takes_its_tasks_along`, `test_task_workflow_realign.py::test_another_default_takes_along_the_tasks_of_projects_without_their_own` |

The two counterexamples are proved, not observed: a configuration, a task and
one step from a coherent state to an incoherent one. A task left there could
never move again, because `set_state` asks for a transition of the new
workflow out of a state of the old one. In production on 2026-12-06,
read-only: 0 of 1778 live tasks were outside their project's workflow, and
no project had a workflow of its own yet.

The corrected operations (`FSTEP`) are what the code now does
(`services/tasks.py`, `realign_state`): a task whose workflow changes keeps
its state when that state is in the new workflow, and otherwise goes to its
counterpart there (`services/workflow.py`, `counterpart_state`: the station of
the same name, a terminal state for finished work, else the initial state).
The proof asks of the counterpart only that it lands in the workflow it is
given (`REALIGN_IN`), so the choice among the states is free and the
theorem covers it whatever it is. A new default workflow is the same step for
every project without a workflow of its own. With these operations every step
keeps the invariant (`FSTEP_KEEPS`), and so does every sequence of steps from
creation (`EVERY_REACHABLE`), for every configuration.
`test_task_workflow_realign.py` checks each operation against the database:
against the code before the fix every test there failed on the state.

## Slice 2: dependencies stay acyclic (`Deps.sym`)

The graph is the relation "some dependency has p as predecessor and s as
successor", whatever its type, which is the graph the cycle check reads.
Invariant: no walk of one or more edges comes back to where it started.

| operation | code (2.6, task 10cad1bb) | the invariant | test |
|---|---|---|---|
| add p -> s, refused when a walk leads from s to p (the empty one too, so p = s is refused) | `services/dependencies.py`, `_insert` (a new one, and a removed one put back) | kept (`ADD_KEEPS`) | `test_dependency_sequences.py::test_any_sequence_of_additions_and_removals_stays_acyclic` |
| remove a dependency | `services/dependencies.py`, `remove_dependency` | kept (`DEL_KEEPS`) | `test_dependency_sequences.py::test_removing_a_dependency_keeps_the_graph_acyclic_and_frees_its_walk` |
| any sequence of the two, one at a time, from no dependencies | | holds (`EVERY_REACHABLE_ACYCLIC`) | `test_dependency_sequences.py::test_any_sequence_of_additions_and_removals_stays_acyclic` |
| two additions at the same time, as the code ran before task 10cad1bb | a plain read of the graph with no lock | **broken** (`CONCURRENT_ADDS_BREAK`) | |
| the same, with the workspace's graph locked from the read to the commit | `services/dependencies.py`, `_insert` | one addition at a time, so `EVERY_REACHABLE_ACYCLIC` applies | |

The check is exactly the precondition the proof needs: `ADD_KEEPS` assumes
nothing else. What broke it was the interleaving. Each addition read the
graph, found no walk back, and inserted; two of them that read the same
graph each passed, and together they closed a cycle (0 -> 1 and 1 -> 0 from
no dependencies). `test_dependency_cycle_race.py` reproduced it against the
database before the fix: both edges committed. Now an addition takes a
transaction-scoped lock on its workspace's graph before reading it, so the
second one waits for the first to commit, sees its edge and is refused.
Removal takes no lock, because `DEL_KEEPS` needs none.

## Slice 3: readiness and progress (`Ready.sym`)

The rule is `services/readiness.py:43-85`: an incoming dependency from p
holds a task back when p is not soft-deleted and, for FS, p is not finished,
or, for SS, p has not started (no `actual_start`, in its initial state, not
finished). FF and SF never hold a start back.

| claim | theorem | test |
|---|---|---|
| closing, starting or deleting a predecessor never holds a ready task back | `PROGRESS_KEEPS_READY` | `test_readiness.py::test_progress_of_a_predecessor_never_holds_a_ready_task_back` |
| reopening a predecessor, or restoring a deleted one that is not finished, holds its FS successor back again, whatever the successor's own state | `REOPEN_HOLDS_BACK` | `test_readiness.py::test_a_reopened_or_restored_predecessor_holds_its_successor_back_again` |
| in a finite acyclic graph every open task waits, directly or through others, on an open task that nothing holds back | `PROGRESS` | `test_readiness.py::test_every_open_task_waits_on_an_open_task_nothing_holds_back` |
| so, with the graph of FS and SS dependencies, some work can always start: there is no deadlock | `NO_DEADLOCK` | `test_readiness.py::test_some_open_task_can_always_start_whatever_the_dependencies` |

### Classes

The rule reads four facts of a dependency's predecessor and the
dependency's type. A test that names a theorem of this slice meets every
combination of them that the services can produce, plus the one boundary
the rule does not read, since a rule that read it would differ from the
theorem only there. The table is what a verification checks the tests
against. Five rounds of checking found, one at a time, a case missing from
the graphs: a started predecessor still in its initial state, one both
initial and terminal, an FF and an SF pair, and a predecessor in another
project.

| column | values | reachable |
|---|---|---|
| type | FS, SS, FF, SF | all four |
| `dl` deleted | no, yes | any task can be deleted, in any state |
| `tm` in a terminal state | no, yes | both |
| `st` has an `actual_start` | no, yes | in any state: only time tracking writes it (`time_tracking._touch_actual_start`) |
| `iq` in its workflow's initial state | no, yes | both. Initial and terminal at once only in a workflow whose initial state is terminal, which `create_workflow` accepts and the default workflow does not have |
| boundary | same project; another project on the same workflow; a project on another workflow | all three (`add_dependency` reads neither project nor workflow) |

That gives 4 × 16 × 3 = 192 classes. `_class_graph` in `test_readiness.py`
builds one dependency of each, with a successor of its own that is open.
Seed 1 of `test_every_open_task_waits_on_an_open_task_nothing_holds_back`
and of `test_some_open_task_can_always_start_whatever_the_dependencies`
carries them, and both tests assert that every class is in the graph
(`_CLASSES <= rows.classes()`). The first test then compares each edge the
code holds back with the one Ready.sym's rule gives from the rows. The
second compares each open task the code holds back with the one the rule
gives. `REOPEN_HOLDS_BACK`'s test runs each of its cases twice: with the
predecessor in its successor's project, and in a project on a workflow of
its own.

Not columns, kept out by decision or by scope:

- the successor's own state. The rule does not read it (below), and
  `REOPEN_HOLDS_BACK`'s test holds a started successor back;
- archiving, which the rule does not read (below);
- the lag, which is the scheduler's (`services/readiness.py`).

`NO_DEADLOCK` rests on acyclicity, which `Deps.sym` proves for every
reachable graph, and on finiteness, which a workspace has. It says that a
task can start, not that it can finish: that needs every state of its
workflow to reach a terminal one. `create_workflow` and `update_workflow`
refuse a workflow where some state cannot (`workflow.dead_end`,
`_assert_every_state_finishes` in `services/workflow.py`), so the two
together give progress to completion.

Two things the model shows the rule does not look at, kept by decision:

- an archived predecessor holds back like any other. Archiving puts a task
  out of sight, it does not finish it, and a successor that needed the work
  still needs it;
- the successor's own state. A task already started reads as blocked when a
  predecessor is reopened, or when it was started while held back, since
  `set_state` does not consult readiness. Reading it as blocked is true:
  something it depends on is open again.

Measured in production on 2026-12-06, read-only, 2 workspaces, 243
dependencies, 73 open tasks held back by an open FS predecessor: 0 workflow
states without a path to a terminal state, 0 tasks held back by an archived
predecessor, 3 tasks already past their initial state and held back.

## Slice 4: who closes work (`Close.sym`, task b871a510)

Claim: in every situation a task can reach, a move by a model into a state
that closes work is taken only from a checking station, by a worker that did
none of the work of the current round, whose principal did none of it with
no worker, and that did not hand the task in, and with no person as the
task's verifier (`MODEL_CLOSES_ONLY_OTHERS_WORK`).

"The work of the current round" is a ghost the code does not have: the
workers that held the task outside a station since it last reopened. The
guard reads records instead (a round counter on the task, the round and a
station stamp on each lease), and the theorem is that the records cover the
ghost (`INV`: whoever worked in this round has a lease row of this round
taken outside a station), so refusing the authors the records show refuses
everyone who worked. Work held with no worker is a ghost of its own, keyed by
the credential (`wc`, the lease rows `lc`): the verification of task b871a510
found that the first version of this slice gave every lease a worker, and so
proved nothing about an agent that worked with none, handed the task in, then
opened a worker on the same credential and closed it, which the code
accepted. Each worker's credential is fixed when it opens (`cr`, universally
quantified), and the rows and the guard read the credential's principal
(`ky`: the assistant for an assistant's tokens, the person for any other),
while the ghost records the token that did the work. The second and third
verifications found the slice, and the code, keyed by something finer than
the principal (the token, then the token for everything but an assistant),
so a rotated secret and a reissued CLI login were new credentials to both.
The claim now covers every credential with the closer's principal. Since
the third verification a model takes no lease without a worker
(`task_leases._admit`); `TAKEC` stays an operation because the rows it
wrote stay on record, and the claim covers every task that went through
one. The station flags are not fixed: a person may change them at any step
(`FLAG`), which is why a lease stamps them when taken.

The fourth verification found that the slice modelled no person's take and
no model working under a lease it did not take, and that the code let an
agent token of a person renew the person's lease and work under it: a lease
with no worker was held by its user. A person's take (`PTAKE`) writes no
row the guard reads, because it is no model's; a model works under a lease
only when its worker took it (`UNDER k j` has a step only for `j = k`,
`UNDER_OWN_ONLY`), and never under a person's (`UNDERP` has no step,
`NOT_UNDER_A_PERSON`), which is `Holder.holds` comparing the worker.

The fifth verification found that a model's move changed no record and no
work in the slice (`MSETC` was a bare move), so the claim held by
definition for the one model that moves a task without holding it: a
dispatched run or a Telegram turn moved the task into the station, and the
code made nobody the author of that work. A move now records its maker
(`task_moves`, `RECORD`): `MSET` under its worker, `MSETC` under the
principal of its credential, `MSETU` under every principal when the server
cannot name one, and a move out of a state that is not a station is work
(`RECORDED_MOVE_KEEPS`). The same verification moved a task to a project
whose workflow has a same-named state that closes work: `REALIGN` and
`REALIGNP` put the task into a state that closes work only from one that
does (`REALIGN_NEVER_CLOSES`, `REALIGNP_NEVER_CLOSES`), which is
`workflow.counterpart_state` falling back to the initial state.

The sixth verification asked whether the claim survives a person editing
the workflow, which can make a state close work that did not. A run no
longer fixes the configuration: each step is taken under its own (`RUN`),
and a person's edit (`WFSET`) changes no record. The claim holds, and the
reason is worth stating: the invariant is about records, which never read
`cw`, and the guard reads `cw` at the close. What the edit can do is put a
task into a state that closes work without any move, which is a person's
act and not a model's close. The same verification found that a change of
workflow by a model the server cannot name recorded its work under one
principal (`REALIGN`); it is `REALIGNU`, under every principal, as the
code's trigger records it.

| operation | code (2.6, task b871a510) | the invariant | test |
|---|---|---|---|
| a lease under a worker, recorded as a take by its insert | `services/task_leases.py`, `_insert_lease`; trigger `trg_task_leases_record_take` | kept (`RW_KEEPS`) | `test_round10_corrections.py::test_a_lease_gone_or_rewritten_leaves_its_holder_an_author` |
| a lease a model took with no worker, before 2.6 refused it, under the credential's principal | on record; `services/task_leases.py`, `_admit` now refuses it | kept (`RC_KEEPS`) | `test_task_close_check.py::test_work_without_a_worker_binds_its_principal` |
| a move by a model, with the guard, recorded under its worker; it names its worker as the one that handed the task in only when it ends that worker's own lease (a handoff) into a station | `services/tasks.py`, `set_state` and `reopens`; `services/task_leases.py`, `arm_move` and the trigger `trg_tasks_record_move`, `assert_may_close`, `round_author`, `release_on_transition` | kept (`RECORDED_MOVE_KEEPS`) | `test_close_sequences.py::test_any_sequence_keeps_every_worker_that_worked_an_author` |
| a move by a model naming no worker, holding nothing (a dispatched run, a Telegram turn), which closes nothing and is recorded under its principal | `services/task_leases.py`, `arm_move` and the trigger `trg_tasks_record_move`, `mover_principal`, `assert_may_close` (rule 1) | kept (`RECORDED_MOVE_KEEPS`, `NO_WORKER_NO_CLOSE`) | `test_task_close_check.py::test_a_move_a_model_made_holding_nothing_makes_its_principal_an_author` |
| the same by a model whose principal the server cannot name, recorded under every principal | `services/task_leases.py`, `mover_principal` (`principal_named` false), `round_author` | kept (`RU_KEEPS`) | `test_task_close_check.py::test_work_nobody_can_be_named_for_makes_no_worker_its_author` |
| a change of workflow, caused by a model or by a person, never into a state that closes work from one that does not | `services/tasks.py`, `realign_state`; `services/workflow.py`, `counterpart_state` | kept, and never closes (`REALIGN_NEVER_CLOSES`, `REALIGNP_NEVER_CLOSES`) | |
| the same, caused by a model whose principal nobody named, recorded under every principal | `services/task_leases.py`, `arm_move`; trigger `trg_tasks_record_move` | kept, and never closes (`REALIGNU_NEVER_CLOSES`) | |
| a person edits the workflow: transitions, the states that close or end the work | `services/workflow.py`, `update_workflow` | kept (`WFSET`; `RUN` takes each step under its own configuration) | |
| a move by a person or the system, a realignment | `services/tasks.py`, `set_state`, `realign_state` | kept (`MOVED_KEEPS`) | `test_close_sequences.py::test_any_sequence_keeps_every_worker_that_worked_an_author` |
| the verifier, by a person or by a model | `services/tasks.py`, `set_verifier` | kept (`SAMEBUT_KEEPS`) | `test_close_sequences.py::test_any_sequence_keeps_every_worker_that_worked_an_author` |
| the station flags rewritten | `services/workflow.py`, `update_workflow` | kept (`SAMEBUT_KEEPS`) | `test_close_sequences.py::test_any_sequence_keeps_every_worker_that_worked_an_author` |
| a person's take from their own session, no worker and no token | `services/task_leases.py`, `acquire`, `_insert_lease` | kept (`SAMEBUT_KEEPS`) | `test_close_sequences.py::test_any_sequence_keeps_every_worker_that_worked_an_author` |
| a model's work under the lease of its own worker: a renewal, a take again, a move as holder | `services/task_leases.py`, `Holder.holds`, `renew`, `acquire`, `assert_may_move` | kept (`UNDER_KEEPS`) | `test_close_sequences.py::test_any_sequence_keeps_every_worker_that_worked_an_author` |
| a model's work under another worker's lease or a person's | `services/task_leases.py`, `Holder.holds` | refused (`UNDER_OWN_ONLY`, `NOT_UNDER_A_PERSON`) | `test_task_possession.py::test_a_second_worker_cannot_renew_what_another_holds`, `test_verify_round4_attacks.py::test_work_a_model_did_under_a_persons_lease_makes_it_an_author` |
| any sequence of them from creation | | holds (`RUN_KEEPS`, `CREATE_OK`) | `test_close_sequences.py::test_any_sequence_keeps_every_worker_that_worked_an_author`, `test_close_sequences.py::test_a_new_task_has_no_author_and_no_record` |
| any step, and any sequence of steps, on the records the guard reads | `task_moves`: the takes (trigger `trg_task_leases_record_take`), the moves (`trg_tasks_record_move`) and the handoffs, which the application's role may insert and never update nor delete (migrations 0060, 0063) | only grow (`STEP_GROWS`, `RUN_GROWS`) | `test_close_sequences.py::test_any_sequence_keeps_every_worker_that_worked_an_author`, `test_round10_corrections.py::test_the_record_of_a_round_is_not_rewritten_whoever_the_session_says_it_is` |

The records the guard reads (`LS`, `LC`, `HB`) only grow: no step removes a
row (`STEP_GROWS`, `RUN_GROWS`). This is an assumption the database imposes
by privilege, not by asking who calls: `task_moves`, the one table the
author predicate reads, is granted to the application's role for insert and
read only, so no session takes a row away, whatever settings it arms (a
model never holds a connection; whoever runs SQL as the application can arm
a person's settings, docs/adr/0102). The tenth verification of task
b871a510 erased an author from a model's session: one UPDATE of the
handoff, then a column of the task (`tasks.handed_over_by_worker_id`) that
the next move cleared, and two DELETEs, of the leases and of the moves. The
handoff is now a row (`HB k q t`: worker `k` handed the task into station
`t` entering round `q`), appended and read for the round and the state the
task is in, and the leases are read through the take their insert wrote.

The round (`RND`) moves only on a step that reopens the task, by one, and
the model has no other step that moves it; a round that advanced on every
move stops the proof (below). That is the second assumption the database
imposes on every session: the application writes `tasks.work_round`, so
the trigger `tasks_round_only_on_reopen` (migration 0063) admits a change of
it only by one, and only in the write that is a reopen as
`services.tasks.reopens` defines it, and refuses a reopen that does not move
it. The eleventh verification moved the round by one UPDATE from a model's
session, and from a person's, and the author closed its own work.

What the model leaves out, each a limit of the claim rather than of the
proof: a worker is a number, so the same model behind two workers is two
workers (docs/adr/0102); work done without a lease is not work to the model
either; and the lease itself (rule 1 of the guard) is not modelled, because
the claim does not depend on it. The step relation is the code read by hand,
as in the other slices.

The claim is safety only: the guard refuses everyone who worked. That it
refuses no one else (a reopen lets an earlier author check the new round)
is not claimed here, and a model that never advanced the round would still
satisfy it; `test_a_reopen_starts_a_round_the_earlier_author_may_check` is
what covers that direction. Three changes to the model each stop the proof:
the guard reading only the handoff and not the leases, the round advancing
on every move instead of on a reopen, and a lease recording no station
stamp (every lease read as taken in a station). A move that replaces the
handoffs instead of adding to them stops `STEP_GROWS`.

A second part of the slice models the evidence a closing state that asks
for a person's decision needs (`EV`, `ESTEP`): a model closes such a task
only on a decision about it that no person revoked, taken in the round the
task is in now (`WONTFIX_ONLY_ON_A_LIVE_DECISION_OF_THIS_ROUND`). The
invariant is that every decision was taken in a round the task has reached
and that only a decision taken is revoked (`EINV`, `ESTEP_KEEPS`,
`ERUN_KEEPS`); from it, a reopen retires every decision taken before it
(`REOPEN_LEAVES_NO_DECISION_OF_THE_ROUND`, `REOPEN_RETIRES_THE_DECISIONS`),
and a revocation is never undone, so a revoked decision closes nothing
whatever happens after it (`REVOKED_STAYS_REVOKED`,
`REVOKED_CLOSES_NOTHING`). Deciding and revoking are a person's acts alone,
by the service and by the database, so the model has no step of a model's
that takes them. The ninth verification of task b871a510 found a decision
outliving the person's reopen of the task: the decision recorded no round.

| operation | code (2.6, task b871a510) | the model | the invariant | test |
|---|---|---|---|---|
| a person decides | `services/person_decisions.py`, `decide`, which reads each task's round; the trigger on `person_decision_tasks` refuses a link whose task has left that round (a reopen committed in between, tenth verification) instead of rewriting it (migration 0063) | `EDECIDE` | kept (`ESTEP_KEEPS`) | `test_decision_sequences.py::test_any_sequence_keeps_every_decision_within_its_round` |
| a person revokes, once | `services/person_decisions.py`, `revoke`; trigger `person_decisions_revoked_by_a_person` | `EREVOKE` | kept (`ESTEP_KEEPS`) | `test_decision_sequences.py::test_any_sequence_keeps_every_decision_within_its_round` |
| a reopen | `services/tasks.py`, `set_state`, `reopens` | `EREOPEN` | kept (`ESTEP_KEEPS`) | `test_decision_sequences.py::test_any_sequence_keeps_every_decision_within_its_round` |
| a model closes on a decision | `services/task_leases.py`, `assert_may_close`; `services/person_decisions.py`, `check_for_close` | `EWONTFIX` | kept (`ESTEP_KEEPS`) | `test_decision_sequences.py::test_any_sequence_keeps_every_decision_within_its_round` |
| any sequence of the four, from a task with no decision | | | holds (`ERUN_KEEPS`) | `test_decision_sequences.py::test_any_sequence_keeps_every_decision_within_its_round` |

Dropping the round from the close's condition (`DR a d = RD a` in
`EWONTFIX`) stops `REOPEN_RETIRES_THE_DECISIONS`; letting a revoke step
clear the revocation of another decision stops `REVOKED_STAYS_REVOKED`.

A third part models the report a check ends with (`CHK`, `CEND`, task
24fd10b4): a check that examined nothing never closes the work
(`ZERO_COUNT_NEVER_CLOSES`). Each acceptance command carries its exit code
and, where the checker counted it, how many elements it examined
(`checked_count`); a command examined nothing when that count is zero, or
when its runner says so by its exit code (pytest's 5, "no tests ran"),
whatever count the checker declared (`NOTHING`,
`NOTHING_RAN_NEVER_CLOSES`). The guard reads the commands one at a time
(`GREEN`) and the claim is about any of them, wherever it sits in the
report (`GREEN_ALL`); it refuses nothing else, so a report whose commands
all examined something, or count nothing, as every command recorded before
the count existed does, still closes (`ALL_GREEN`, `COUNTED_MAY_CLOSE`). A
send-back may carry such a command: it is the failure it reports.

| operation | code (2.6, task 24fd10b4) | the model | the claim | test |
|---|---|---|---|---|
| a check ends in a close, the report refused when a command examined nothing | `services/verifications.py`, `check_report`, `counted_nothing`, `_NOTHING_RAN`; called by `services/tasks.py`, `set_state` | `CEND`, `NOTHING`, `GREEN` | never closes (`ZERO_COUNT_NEVER_CLOSES`, `NOTHING_RAN_NEVER_CLOSES`) | `test_check_counted_nothing.py::test_a_close_on_a_command_that_counted_zero_is_refused`, `test_check_counted_nothing.py::test_a_pytest_that_ran_no_test_is_refused_as_a_close` |
| a check ends in a close on commands that examined something or count nothing | the same | `CEND`, `GREEN` | closes (`COUNTED_MAY_CLOSE`, `ALL_GREEN`) | `test_check_counted_nothing.py::test_a_close_on_commands_that_examined_something_is_recorded_with_their_counts` |

Reading only the first command of the report (`GREEN` without its
recursion) stops `ZERO_COUNT_NEVER_CLOSES`, and so does dropping the count
from `NOTHING`. What the model leaves out: the count and the exit code are
what the checker says, and the server checks their shape, not their truth;
a runner that exits 0 or 1 on an empty selection (cargo test, go test,
vitest) is caught only by the count its checker reports.

## Slice 5: a task returns to a person (`Escalate.sym`, task f17b0650)

Claim: no task stays in an agents' loop past a threshold a person set.
Whatever agents and people did to a task since it was created, a run of
agents' moves from there holds at most n send-backs together with those
already counted, where n bounds the thresholds of the workspace's
workflows, and none at all if the task waits for a person
(`AGENT_LOOP_BOUNDED`). The invariant is that the task's threshold is one a
person set and that a task that does not wait has counted fewer than n
(`ESC_INV`). The send-back that reaches the threshold of the task's workflow,
one with a spec cause, an agent's own escalation and a possession that
reaches the budget all leave the task waiting, and no agent's move is
enabled on a waiting task (`WAITING_STOPS_AGENTS`), deleting, archiving,
purging it with its project or client and moving it to another project
included. In the code that guard is the triggers of migration 0062 on
`tasks`, `task_tags` and `task_leases`, which every door and every cascade
reaches; the second, third and fourth verifications each found a door that
the services' own check did not cover, the fourth a renewal of a waiting
task, which `MMOVE` had always refused and `renew` had not.

A second claim bounds the budget in seconds (`NO_OVERRUN`): whatever the
task's possessions did, what a model holds is granted no further than the
budget, because a model's take is granted at most what the budget leaves
and a renewal past it ends the possession. The third verification measured
86400 seconds over a budget through a pull, which granted what was asked.

| operation | code (2.6, task f17b0650) | the invariant | test |
|---|---|---|---|
| a send-back by an agent, or by a person on a task that does not wait | `services/escalations.py`, `after_check`, `failures_since_last`; `services/tasks.py`, `set_state` | kept (`BACK_KEEPS`) | `test_escalation.py::test_the_send_back_that_reaches_the_threshold_returns_the_task` |
| any other move, a take, a renewal, or a budget set, that may reach the budget | `services/escalations.py`, `after_spend`, `set_budget`; `services/task_leases.py`, `_admit` (for `acquire`, `pull`, `renew`), `release` | kept (`SPEND_KEEPS`) | `test_escalation.py::test_a_task_whose_budget_is_spent_returns_to_a_person` |
| an agent's own escalation, for scope or spec | `services/escalations.py`, `escalate` | kept (`WAIT_KEEPS`) | `test_escalation.py::test_an_agent_escalates_scope_with_a_request_and_lets_go` |
| an agent deleting, archiving or restoring the task | `services/tasks.py`, `_set`; trigger `tasks_waiting_guard` | kept (`ESC_STEP_KEEPS`) | `test_escalation.py::test_no_model_deletes_archives_or_rehomes_a_waiting_task`, `test_escalation.py::test_the_database_refuses_a_model_what_a_waiting_task_forbids` |
| an agent purging the task with its project or client | `services/taxonomy.py`, `purge_project`, `purge_client`; triggers `tasks_waiting_guard`, `task_tags_waiting_guard` | kept (`ESC_STEP_KEEPS`) | `test_verify_round3_attacks.py::test_a_model_cannot_purge_the_project_of_a_waiting_task` |
| an agent moving the task to another project, whose workflow has another threshold; out of a checking station unclosed, a send-back counted against the threshold it leaves | `services/tag_assignment.py`, `set_structural`; `services/tasks.py`, `realign_state` (cause `realigned`); trigger `task_tags_waiting_guard` | kept (`HOME_KEEPS`, `ESC_STEP_KEEPS`), counted (`BK`) | `test_escalation_sequences.py::test_a_rehome_out_of_no_station_keeps_the_count_and_takes_the_new_threshold`, `test_escalation_sequences.py::test_an_agent_rehome_out_of_a_station_is_a_send_back_against_the_threshold_it_leaves`, `test_escalation.py::test_no_model_deletes_archives_or_rehomes_a_waiting_task` |
| any of the agent's moves on a waiting task, a take or a renewal included | migration 0062, the triggers; `services/escalations.py`, `assert_not_waiting` for the readable refusal, asked by `task_leases._admit` for every take and renewal; `pull` skips the task | refused (`MSTEP_IDLE`) | |
| a person's send-back or move on a waiting task | `services/tasks.py`, `set_state` | kept (`WAIT_KEEPS`) | `test_escalation.py::test_the_count_starts_again_after_the_task_came_back` |
| a person moving the task to another project, giving a project another workflow, or changing a threshold | `services/workflow.py`, `set_project_workflow`; `services/escalations.py`, `set_threshold` | kept (`HOME_KEEPS`) | `test_escalation_sequences.py::test_a_rehome_out_of_no_station_keeps_the_count_and_takes_the_new_threshold` |
| the resolution of one reason, or a person's move into a state that ends the work | `services/escalations.py`, `resolve`, `resolve_by_move` | kept, and the count starts again; the task still waits while another reason that stops the models is open (`RES_KEEPS`) | `test_escalation.py::test_the_count_starts_again_after_the_task_came_back` |
| any sequence of them from creation | | holds (`ESC_RUN_KEEPS`, `ESC_CREATE_OK`) | `test_escalation_sequences.py::test_any_sequence_keeps_a_task_that_does_not_wait_below_the_highest_threshold`, `test_escalation_sequences.py::test_a_new_task_starts_counted_at_zero_and_not_waiting` |

The count starts again at the resolution, not at the escalation: a person's
send-back while the task waits is counted until they decide and not after,
which is what `failures_since_last` reads (the latest of each escalation's
resolution or, while it is open, its raising, over the reasons that stop
the models).

The bound is the highest threshold, not the task's own: the second
verification of task f17b0650 found that the first version of this slice
fixed the threshold, so it said nothing about an agent moving the task to a
project whose workflow has a higher one, which the code allows while the
task does not wait. With that move modelled, the run is bounded by the
highest threshold a person set (from 1 to 100) and not by the one the task
started under.

| operation on a possession | code (2.6, task f17b0650) | `HINV` | test |
|---|---|---|---|
| a model's take, granted at most what the budget leaves | `services/task_leases.py`, `_admit`; `services/escalations.py`, `seconds_left` | kept (`HSTEP_KEEPS`) | `test_escalation.py::test_a_take_is_granted_no_more_than_the_budget_leaves` |
| a person's take or renewal, which the budget does not bound | `services/task_leases.py`, `_admit` | kept (`HSTEP_KEEPS`) | `test_escalation.py::test_a_take_is_granted_no_more_than_the_budget_leaves` |
| a model's renewal, granted within the budget or refused, the possession ended; none while the task waits (`MMOVE`) | `services/task_leases.py`, `_admit`; `services/escalations.py`, `renewal_over_budget`, `refuse_renewal` | kept (`HSTEP_KEEPS`) | `test_escalation.py::test_a_renewal_past_the_seconds_budget_is_refused_and_ends_the_possession` |
| the end of a possession | `release`, `release_on_transition`, `sweep_expired` | kept (`HSTEP_KEEPS`) | `test_escalation_sequences.py::test_spent_and_granted_never_pass_the_budget_across_possessions` |
| any sequence of them | | holds (`HRUN_KEEPS`, `NO_OVERRUN`) | `test_escalation_sequences.py::test_spent_and_granted_never_pass_the_budget_across_possessions` |

What the model leaves out: in the loop bound the budget is a boolean per
move, not the sums the code adds; in the possession bound the budget is
fixed for the run, so a person lowering it does not shorten a possession
already granted (ADR-0104, Limits). The proposal the code requires of an
agent is not modelled, because the bound does not depend on it. Removing the wait guard
from an agent's move to another project, or from its deleting the task,
stops the proof (`MSTEP_IDLE` and everything after it), and so does
removing it from an agent's send-back or from its purge; granting a
model's take without the budget's bound stops `NO_OVERRUN`.

A move to another project that takes the task out of a checking station
without closing it is a send-back, by an agent (`MHOME x t` with `x`, `BK`
1) or by a person (`PHOME x t` with `x`): the eighth verification of task
f17b0650 looped a task four times through a project whose workflow has no
station, and nothing was counted; the ninth found the slice counting
nothing for a person's move, which the code counts.

A third claim is about what waits for a person: from a state in the list,
no run of steps a model takes, however long, leaves it
(`ROUND_STAYS_IN_FRONT_OF_THE_PERSON`, over `VRUN` and `MODELS`). The ninth
correction stated it as a tautology in which the run played no part, and
ADR-0104 cited it as the proof of the view (tenth verification). An
escalation is one reason,
several may be open together, one per reason, and resolving one leaves the
others as they were (`RES_LEAVES_THE_OTHERS`). A round only a person may
close is no escalation: the list of tasks waiting for a person is computed
from the open escalations and the moves whenever it is read, so a task not
deleted, in any state but one that closes the work, in such a round is in
it whatever was raised, resolved, moved, edited or restored. No step a
model can take, nor a restore, takes a task in the list out of it
(`HIDDEN_ONLY_BY_A_PERSON`): a model's move neither closes the work nor
reopens the task into a new round, and a model's delete or archive is
refused (`MODEL_ARCHIVES_NO_ROUND`); a restored task is listed at once
(`RESTORED_IS_SHOWN`). The seventh correction kept the round as an
`unattributed` escalation in step with every write, and the eighth
verification found writes that left it out of step (a restore, an edit of
the workflow while the task was deleted, a model's archive). The eighth
correction listed the round only in a checking station; the ninth
verification found a model's move out of the station taking it off the
list, the theorem having looked at the delete alone.

| operation | code (2.6, task f17b0650) | the view | test |
|---|---|---|---|
| a reason raised, a reason resolved | `services/escalations.py`, `_raise`, `resolve` | read (`RES_LEAVES_THE_OTHERS`) | `test_task_close_check.py::test_each_reason_waits_on_its_own` |
| a model's move or change of project | `services/tasks.py`, `set_state`, `realign_state`; trigger `tasks_waiting_guard` refuses, in a round only a person closes out of a state that closes the work, a move into one and a reopen | `VMSET`, kept in the list (`HIDDEN_ONLY_BY_A_PERSON`) | `test_round9_corrections.py::test_no_model_write_takes_the_round_off_the_view` |
| a person's move, an edit of the workflow (a person's alone), a reopen by a person | `services/tasks.py`, `set_state`; `services/workflow.py`, `update_workflow` | `VPSET`, read, nothing to keep | |
| a model's delete, soft delete or archive of a task in a round only a person closes, in any state but one that closes the work | trigger `tasks_waiting_guard` (migration 0062), `task_round_needs_person` | refused (`HIDDEN_ONLY_BY_A_PERSON`, `MODEL_ARCHIVES_NO_ROUND`) | `test_verify_round9_attacks.py::test_a_model_does_not_take_a_round_only_a_person_closes_out_of_sight`, `test_verify_round8_attacks.py::test_a_model_does_not_hide_a_round_only_a_person_closes` |
| a person's delete or archive | `services/tasks.py`, `_set` | the person's decision; archived tasks stay listed | |
| a restore | `services/tasks.py`, `restore_task` | listed at once (`RESTORED_IS_SHOWN`) | `test_verify_round8_attacks.py::test_a_restored_task_in_a_round_only_a_person_closes_is_in_front_of_the_person` |

Letting a model delete such a task (dropping `~(~c /\ p)` from `VMDEL`),
or letting a model's move close the work or start a new round (dropping
`~x /\ q` from `VMSET`), stops `HIDDEN_ONLY_BY_A_PERSON`, and with it
`ROUND_STAYS_IN_FRONT_OF_THE_PERSON`; so does counting a person's
resolution (`VRES`) among a model's steps.

Two assumptions of the view are not the services' to keep, and the database
imposes them by privilege, whoever the session says it is:

- `VMSET` changes neither the open reasons nor the moves already recorded:
  `task_moves`, from which a round only a person closes is read
  (`task_round_needs_person`), is granted to the application's role for
  insert and read only, so no session deletes or rewrites a move
  (migration 0060);
- only `VRES`, a person's step, closes a reason: `task_escalations` is
  granted for insert, read and an update of the three columns of a
  resolution only, with no delete, and a trigger refuses to undo, repeat,
  redate or reattribute a resolution (migration 0062).

That the resolution is a person's (the `MODEL` of `VRES` is false) is held
by the service and, as a second line against a bug of the server, by the
same trigger refusing a session armed as a model; it is not held against
whoever runs SQL as the application, who can arm a person's settings
(docs/adr/0104). The tenth verification deleted the moves and resolved and
deleted an escalation by SQL from a model's session; each is now refused
with permission denied, from a person's settings too.

A fourth claim is about the task's content while it waits (task
bbc79ac7): from a waiting task, no run of steps models take, however long,
changes what the person was asked to decide about, and the task still waits
at the end (`CONTENT_HELD_WHILE_WAITING`, over `CRUN` and `CMODELS`, from
`CONTENT_STEP_HELD`). The wait does not silence the model, whose comment
lands (`COMMENT_WHILE_WAITING`), and holds nothing once no escalation is
open (`EDIT_AFTER_RESOLUTION`). Before migration 0093 the triggers of 0062
held only the acts that take the task out of the person's hands, and an
agent that escalated with reason `scope` rewrote the description of the
waiting task with a 200 (round 6 of task 6568cd4d).

| operation | code (2.6, task bbc79ac7) | the claim | test |
|---|---|---|---|
| a model's write on the task's columns, checklist, tags, collaborators, or an edge with the task at either end | triggers `tasks_waiting_guard`, `task_tags_waiting_guard`, `task_checklist_items_waiting_guard`, `task_collaborators_waiting_guard`, `task_dependencies_waiting_guard` (migration 0093) | `CONTENT_HELD_WHILE_WAITING` | `test_escalation.py::test_a_model_writes_only_comments_on_a_waiting_task`, `test_escalation_content.py::test_an_agent_comments_on_a_waiting_task_and_edits_nothing_else` |
| a model's write on the task's live children (created, moved in or out, binned, restored, deleted), the rule of its recurrence, or its participants | triggers `tasks_waiting_guard` (now also on INSERT), `task_recurrences_waiting_guard`, `task_participants_waiting_guard` (migration 0095) | `CONTENT_HELD_WHILE_WAITING` | `test_escalation.py::test_a_model_neither_splits_nor_reschedules_a_waiting_task` |
| a model's comment | `services/tasks.py`, `add_comment` | `COMMENT_WHILE_WAITING` | the same two |

The content `x` is the row of `tasks` minus `version`, `updated_at` and
`actual_start` (the marker a time entry stamps), compared whole, so a column added later is held without anyone listing it.
Letting a model's edit through while the task waits (dropping `w ==> y = x`
from `CMEDIT`) stops `CONTENT_STEP_HELD` and with it
`CONTENT_HELD_WHILE_WAITING`. What the model leaves out: the attachments,
the links to notes and between tasks, the reminders and the time a model
records, which stay open to it while the task waits (ADR-0104, amendment of
2026-12-14).

## Slice 6: possession (`Lease.sym`, task df71c84f)

The lease rows of one task, numbered in the order they were inserted (no
row is ever deleted), each unreleased or not, with its fence, its holder,
`acquired_at`, `expires_at`, the instant its deadline was counted from and
`released_at`. Invariant (`LINV`): an unreleased row is the last one
inserted, and the fences grow with the rows.

**Assumption: each step is atomic.** The model's steps (`LSTEP`) are
transactions nothing interleaves with, and no theorem of the slice proves
that; the code discharges it, and the tests below are the ones that notice
when it does not:

- acquire takes the task's row lock (`_lock_task`, which selects the task row
  for update) before it reads the task's lease rows, so a second take of the
  task waits for the first to commit and then reads what it wrote. Measured
  on 2026-12-12 with the `FOR UPDATE` taken out of `_lock_task`:
  `test_verify_df71c84f_attacks.py::test_two_acquires_of_a_free_task_at_once_one_holds_the_other_is_told`,
  `test_verify_df71c84f_attacks.py::test_two_takes_over_an_expired_lease_at_once_issue_one_new_fence`,
  `test_lease_theory.py::test_a_pull_and_an_acquire_of_one_task_at_once_one_holds`
  (the pull first) and three tests of `test_task_lease_interleavings.py`
  named in the acquire row go red; the serial tests of
  `test_lease_theory.py` stay green, because one step after the other
  cannot show the race the lock prevents;
- pull locks the task it chooses in the statement that chooses it
  (`FOR UPDATE ... SKIP LOCKED`), so no other transaction is taking it
  between the choice and the take. The `FOR UPDATE` is what serialises:
  measured on 2026-12-12 with it taken out of the choice,
  `test_lease_theory.py::test_two_pulls_at_once_do_not_receive_the_same_task`
  and `test_lease_theory.py::test_a_pull_and_an_acquire_of_one_task_at_once_one_holds`
  (the acquire first) go red. `SKIP LOCKED` makes the pull step over a
  locked task instead of waiting for it, which is liveness and not
  atomicity: with it taken out alone, no test of the slice goes red
  (measured on 2026-12-12; second verification of the task);
- renew and the end of a row write one row, under its own row lock and only
  while it is unreleased (`released_at IS NULL` in the update of
  `_extend` and `_end_leases`). Measured on 2026-12-12 with that condition
  taken out of `_extend`: two tests of `test_task_lease_races.py` named in
  the renew row go red.

| operation | code (2.6) | the invariant | test |
|---|---|---|---|
| acquire a new possession, after ending the row it found (expired, the caller's own with no worker, or preempted by the owner), under the task's row lock, fence one past the highest ever issued, the time granted clamped by the budget (`LTAKE`) | `services/task_leases.py`, `acquire`, `_lock_task`, `_reclaim_expired`, `_next_fence`, `_admit`, `_insert_lease` | kept (`LSTEP_KEEPS`) | `test_lease_theory.py::test_any_sequence_of_lease_operations_keeps_one_unreleased_row`, `test_lease_theory.py::test_a_pull_and_an_acquire_of_one_task_at_once_one_holds`, `test_verify_df71c84f_attacks.py::test_two_acquires_of_a_free_task_at_once_one_holds_the_other_is_told`, `test_verify_df71c84f_attacks.py::test_two_takes_over_an_expired_lease_at_once_issue_one_new_fence`, `test_task_lease_interleavings.py::test_a_reclaim_waiting_on_the_holders_reacquire_is_refused`, `test_task_lease_interleavings.py::test_the_holders_reacquire_waiting_on_a_reclaim_is_refused`, `test_task_lease_interleavings.py::test_an_idempotent_acquire_waiting_on_a_state_change_takes_a_new_possession`, `test_lease_theory.py::test_a_models_take_records_a_deadline_within_the_budget`, `test_lease_theory.py::test_a_models_take_counts_an_unreleased_rows_spend_up_to_now`, `test_verify_df71c84f_r2_attacks.py::test_a_take_when_the_spend_equals_the_budget_is_refused`, `test_verify_df71c84f_r2_attacks.py::test_a_take_after_a_fractional_spend_stays_within_the_budget`, `test_verify_df71c84f_r2_attacks.py::test_a_take_over_fractional_rows_one_unreleased_counts_their_sum_rounded_once` |
| pull a task nobody holds, chosen under `FOR UPDATE ... SKIP LOCKED`, ending an expired row first, clamped as acquire is (`LPULL`) | `pull`, `_unheld`, `_take`, `_admit` | kept (`LSTEP_KEEPS`) | `test_lease_theory.py::test_any_sequence_of_lease_operations_keeps_one_unreleased_row`, `test_lease_theory.py::test_two_pulls_at_once_do_not_receive_the_same_task`, `test_lease_theory.py::test_a_pull_and_an_acquire_of_one_task_at_once_one_holds`, `test_lease_theory.py::test_a_models_pull_records_a_deadline_within_the_budget` |
| renew with a fence, renew or acquire again with none, as the holder of the unreleased row; past the budget a model's possession ends instead (`LRENEW`, `LEXTEND`) | `renew`, `acquire`, `Holder.holds`, `_admit`, `_extend`; `services/escalations.py`, `renewal_over_budget`, `refuse_renewal` | kept (`LSTEP_KEEPS`) | `test_lease_theory.py::test_any_sequence_of_lease_operations_keeps_one_unreleased_row`, `test_lease_theory.py::test_a_models_renewal_records_a_deadline_within_the_budget`, `test_lease_theory.py::test_a_models_acquire_again_records_a_deadline_within_the_budget`, `test_lease_theory.py::test_a_renewal_to_exactly_the_budget_is_within_it_and_a_microsecond_more_is_not`, `test_verify_df71c84f_r2_attacks.py::test_a_renewal_past_the_budget_by_a_fraction_ends_the_possession`, `test_verify_df71c84f_r2_attacks.py::test_a_renewal_after_a_fractional_spend_within_the_budget_extends`, `test_task_lease_races.py::test_a_renewal_after_the_sweep_does_not_extend_a_released_lease`, `test_task_lease_races.py::test_an_idempotent_acquire_after_the_sweep_takes_the_task_again` |
| the end of a row: release, a move out of its state, a worker closing, preempt, the sweep, a reclaim (`LEND`) | `_end_leases` and its callers, `release_all_for_worker` for a worker closing | kept (`LSTEP_KEEPS`) | `test_lease_theory.py::test_any_sequence_of_lease_operations_keeps_one_unreleased_row`, `test_task_lease_races.py::test_a_worker_closing_while_another_reclaims_logs_once` |
| any sequence of them from no lease | | at most one unreleased row (`ONE_LIVE_LEASE`) | `test_lease_theory.py::test_any_sequence_of_lease_operations_keeps_one_unreleased_row`, `test_lease_theory.py::test_a_pull_and_an_acquire_of_one_task_at_once_one_holds`, `test_verify_df71c84f_attacks.py::test_two_acquires_of_a_free_task_at_once_one_holds_the_other_is_told`, `test_verify_df71c84f_attacks.py::test_two_takes_over_an_expired_lease_at_once_issue_one_new_fence` |

`ONE_LIVE_LEASE` follows from the steps and the assumption above:
`uq_task_leases_live` is a second line, not the reason. Measured on
2026-12-09: with the index dropped, the seeded sequences of
`test_lease_theory.py` still left one unreleased row at most after every
step; those sequences are serial, so they measure the steps and not the
assumption. The seeded sequence closes a worker that holds the task
(measured on 2026-12-12: with `release_all_for_worker` ending nothing, it
goes red).

The fence (`STALE_FENCE_REFUSED`): a renewal presenting the fence of any
possession before the one the task is in is refused, because a take's fence
is above every fence the task issued, released rows included. Only `renew`
reads a fence; a move or a release by the holder presents none, and is
checked by the holder alone (`Holder.holds`, which is Close.sym's
`UNDER_OWN_ONLY`).

A write on the task (claim 2b, task 648296e7, migration 0098). `WRITES` says
when the rows admit a write that names the task as its context (its row,
tags, checklist, collaborators, dependencies, a comment, a note link, a
memory with the task as its source); a write is not a step, since it leaves
the rows as they are. The worker whose last row on the task ended lost
(`expired` or `preempted`) and that has not taken the task again writes
nothing on it, whoever holds it now (`LOST_WRITE_REFUSED`); a write
presenting the fence of any possession before the one the task is in is
refused, the case of a write from a first possession arriving in a second
of the same worker (`STALE_FENCE_WRITE_REFUSED`); the holder of the
unreleased row writes, with its fence or none, which is also the worker
that lost the task and took it again (`HOLDER_WRITES`); a worker that never
held the task writes as anyone does (`NEVER_HELD_WRITES`). The code is one
function, `task_write_lease_lost`, called by the triggers of 0098 and by
`memory.write_blob`; it locks the task's row before it reads the lease,
because a child insert takes that lock only in its foreign-key check, after
the trigger: with the lock taken out,
`test_lease_lost_writes.py::test_a_take_during_the_write_lets_the_write_commit_before_it_or_refuses_it`
goes red (measured on 2026-12-15).

| claim | code (2.6) | test |
|---|---|---|
| `LOST_WRITE_REFUSED` | migration 0098, `task_write_lease_lost`, `trg_*_lease_lost`; `services/memory.py`, `_refuse_lost_task_sources` | `test_lease_lost_writes.py::test_a_worker_that_lost_the_task_to_another_writes_nothing_on_it`, `test_lease_lost_writes.py::test_a_worker_that_lost_a_task_nobody_took_writes_again_once_it_takes_it`, `test_lease_lost_writes.py::test_every_write_naming_the_task_is_refused_to_the_worker_that_lost_it` |
| `STALE_FENCE_WRITE_REFUSED` | the same function, reading `app.lease_fence` (`db.arm_lease_fence`, the REST header `X-Mycelium-Lease-Fence`) | `test_lease_lost_writes.py::test_a_write_from_an_earlier_possession_is_refused_in_a_later_one`, `test_lease_lost_surfaces.py::test_rest_refuses_a_write_presenting_the_fence_of_an_ended_possession` |
| `HOLDER_WRITES` | the same function | `test_lease_lost_writes.py::test_a_worker_that_lost_a_task_nobody_took_writes_again_once_it_takes_it` |
| `NEVER_HELD_WRITES` | the same function | `test_lease_lost_writes.py::test_who_never_held_the_task_or_gave_it_back_writes_as_before` |

The push of a deadline by the worker's activity (a call naming the worker,
`db._stamp_seen`, or a report of the session it joined,
`agent_sessions.report`) is the step `LEXTEND` with its grant capped inside
the budget (`task_leases_keep_alive`), so `EXTEND_WITHIN_BUDGET` covers it:
`test_lease_lost_writes.py::test_the_activity_does_not_push_a_lease_past_the_task_budget`.

Two pulls (`PULLS_DIFFER`): after a pull, no pull of the same task is
enabled before the deadline the first one recorded. That is the pulls one
after the other, which the row lock makes them. Without it two pulls read
the same rows: from a task with no lease the second pull is enabled on what
the first read, with the same fence, and refused on what the first wrote
(`CONCURRENT_PULLS_BREAK`); `test_two_pulls_at_once_do_not_receive_the_same_task`
runs the second while the first is open. The code refuses a held task three
times (`_unheld`, the skip of a live row it finds, the deadline re-read in
`_reclaim_expired`), and the index refuses a second unreleased row whatever
the services do.

The TTL: a take's deadline is the time granted counted from the
`acquired_at` the row records (`TAKE_TTL`, `PULL_TTL`), which is the TTL
asked unless a model's budget binds; a renewal counts its TTL from
`renewed_at` and leaves `acquired_at` where it was (`RENEW_TTL`), so
`expires_at - acquired_at` is the time held until the renewal plus the TTL
granted then. The thirteenth verification of task b871a510 found the
deadline counted from the server's clock and the start written by the
database's; with the two a second apart the difference is not the TTL
(`D1_BREAKS`). Since then every write of a transaction reads the database's
clock (`task_leases._now`).

The budget in seconds is in the steps, as `_admit` applies it, and the
bound is proved from them, not assumed. What the task's possessions spent is
the code's sum of `coalesce(released_at, now) - acquired_at` over its rows
(a row not yet released counted to now: with `spent` reading
`released_at` alone,
`test_lease_theory.py::test_a_models_take_counts_an_unreleased_rows_spend_up_to_now`
goes red, measured on 2026-12-12),
kept in the model as its two halves (`HELD_TO`, the instants the rows ended,
and `HELD_FROM`, the instants they began) because the model's numbers have
no subtraction. A model's take on a task with a budget is refused when the
rows spent it (`after_spend`: spent at or above the budget, the model's
`HELD_TO < bud + HELD_FROM` negated; measured on 2026-12-12 with `>=` turned
into `>`,
`test_verify_df71c84f_r2_attacks.py::test_a_take_when_the_spend_equals_the_budget_is_refused`
goes red), and is otherwise granted the least of the TTL
asked and what the budget leaves (`GRANT` of `LTAKE` and `LPULL`, the
`min(ttl, seconds_left)` of `_admit`); so the deadline the row records plus
what the rows spent before is within the budget (`TAKE_WITHIN_BUDGET`,
`PULL_WITHIN_BUDGET`). A model's renewal, with a fence or acquiring again,
extends the row only when the other rows' spend plus the new deadline less
the row's start is within the budget (`WITHIN`, `renewal_over_budget`), and
ends the possession at that instant otherwise (`refuse_renewal`, an `LEND`
within `LRENEW` and `LEXTEND`); so the row it renews is either within the
budget or ended (`RENEW_WITHIN_BUDGET`, `EXTEND_WITHIN_BUDGET`). Both bounds
hold of steps that exist: a take within the budget and a renewal that leaves
the row live are enabled (`TAKE_WITHIN_ENABLED`, `RENEW_WITHIN_ENABLED`). A
person, and a task with no budget in seconds, are granted the TTL asked.
This is the same bound Escalate.sym states of its grant (`HSTEP_KEEPS`),
now proved of the rows rather than taken from it.

The holder's check is Close.sym's, imported rather than stated again: a
renewal, with a fence or without, is enabled only as Close's step `UNDER`
of the renewer under the holder of the unreleased row, so the row is the
renewer's by `UNDER_OWN_ONLY` (used in the proof of `RENEW_TTL`). Lease.sym
imported Escalate.sym too until the budget was put in its steps (task
df71c84f, second round), and Symbolum refuses a document that imports two
documents declaring one name, so Escalate.sym's operations and invariant
carry the prefix ESC_ (`ESC_INV`, `ESC_STEP`, `ESC_STEP_KEEPS`, ...) and its
person's take is `PHOLD`.

Two more parts of the slice are contracts for code not yet written, and no
test can exercise them until that code exists. Their theorems are in the
contracts `untested.sh` declares, each with the task that will bring the
code and its test, and the script fails once a test names one of them, so
that the entry is removed:

- resource scopes (task c2404273): whatever leases a workspace took and
  ended, two unreleased leases whose scopes conflict are never both
  unflagged, the later one refused or taken flagged
  (`SCOPE_CONFLICT_FLAGGED`). The take checks against every unreleased
  lease, expired or not, because `renew` extends a lease that expired and
  was not swept yet: a check against unexpired leases only would let the
  expired holder renew into a conflict nobody flagged;
- lock order (task d997654d): transactions that wait only for a lock above
  every lock they hold form no cycle of waits (`LOCK_ORDER_NO_CYCLE`, over
  Deps.sym's walks), and two transactions taking two locks in opposite
  orders wait for each other (`OPPOSITE_ORDER_DEADLOCKS`).

What the model leaves out: time is a whole number of seconds and every
write of a transaction reads one clock, which is what `_now` makes true. The
rows' times are microseconds: the code sums the spend to the microsecond and
rounds the sum up to the whole second, once per count (`escalations.spent`,
`renewal_over_budget`). On whole seconds that is the model's `GRANT` and
`WITHIN`; on fractions it never passes the bound. A take is granted up to a
second less than the budget leaves, and is refused once less than a second
is left, where the model would grant the fraction; a renewal is checked
exactly, because the budget is whole seconds and a sum rounded up is within
it exactly when the sum is. Truncating instead, as the code did until the
third round of task df71c84f, passed the bound by less than a second at a
take and less than two at a renewal:
`test_verify_df71c84f_r2_attacks.py::test_a_take_after_a_fractional_spend_stays_within_the_budget`
and
`test_lease_theory.py::test_a_renewal_to_exactly_the_budget_is_within_it_and_a_microsecond_more_is_not`
go red with it (measured on 2026-12-12). The budget is what the step
reads; a person changing it between steps is not a step of this model. Who
may preempt, and the refusals that change nothing, are not modelled,
because the invariant does not depend on them.

Changes to the model that stop a proof: a model's take granted the TTL
whatever the budget leaves (`GRANT` without its clamp) stops
`TAKE_WITHIN_BUDGET` and `PULL_WITHIN_BUDGET`, and a renewal extended past
the budget (`WITHIN` always true) stops `RENEW_WITHIN_BUDGET` and
`EXTEND_WITHIN_BUDGET` (both measured on 2026-12-12); a pull that leaves the
expired row it found unreleased stops `LSTEP_KEEPS`; a take whose fence is not above
the others' stops it too; a renewal that does not compare the fence stops
`STALE_FENCE_REFUSED`; a pull that does not read whether the task is held
stops `PULLS_DIFFER`; a deadline counted from another clock than the start
stops `TAKE_TTL`; a renewal that moves the start stops `RENEW_TTL`; a take
with a scope that checks nothing, or checks one direction of the conflict
only, stops the scope invariant; waiting for a lock not strictly above
those held stops the lock order.

## Slice 7: where work waits for its start (`Pull.sym`, task 47f6a1d0)

Claim: no model starts a task a dependency holds back, through any door,
in one write or in several. A state may await a start
(`workflow_states.awaits_start`, migration 0088), and a task is in work in a
state that neither awaits a start nor is terminal. A model starts a task by
moving it into work from a state out of work, one that awaits a start or a
terminal one, or by writing its start time while it is out of work, which
the start-to-start predicate reads as a start.

- Through every door that writes a task's state, a model that starts a task
  starts one no dependency holds back (`START_RESPECTS_READY`). The doors
  are a datatype, so a door added to the model is a case the proof must
  cover, and each door's admission is the check as the code makes it: the
  service's early answer, the pull's filter and the trigger, and every door
  of a model reaches the trigger, which alone suffices.
- A model writes the start time of a task out of work only when nothing
  holds the task back (`STAMP_RESPECTS_READY`).
- A model does not end a hold on a task that has not started: removing or
  changing the edge, deleting the predecessor, or dropping it without
  closing its work (`RELEASE_IS_A_PERSONS`), whether or not the task sits
  in the bin. A predecessor that closes its work is finished, which is what
  the hold waits for.
- A whole run of a model's moves, stamps, releases, and deletes and
  restores of the task, on a held-back task, from a state out of work with
  no start time, ends out of work with no start time (`NEVER_STARTED`).
  This is the statement that the two-move start through a terminal state
  and the start after a release broke (second verification of task
  47f6a1d0), and the release while the task sat in the bin (fourth
  verification), which no statement about one write can see.
- Realignment starts nothing (`REALIGN_KEEPS_WAITING`): a same-named state
  matches only when both flags agree, and the initial state always awaits a
  start. A workflow validation admits has no state that awaits a start and
  closes work (`AWAITS_NEVER_CLOSES`), which is what keeps
  `REALIGN_NEVER_CLOSES` true.
- A pull from a state that awaits a start hands out only a ready task
  (`PULL_RESPECTS_READY`); keyed on the initial state, as before 0088, it
  did not (`PULL_ON_INITIAL_BREAKS`).

`Ready.sym` is parametric in "has not started" (`iq`): read as "is in a
state that awaits a start", its theorems are the rule of
`services/readiness.py` since 0088, unchanged.

| operation | code (2.6, task 47f6a1d0) | the claim |
|---|---|---|
| a model's `set_state`, the Telegram turn, `agent_run` (`MSET`) | `services/tasks.py`, `readiness.assert_may_start`, then the trigger | `START_RESPECTS_READY` |
| the pull, with or without `transition_to` (`PULLT`) | `services/task_leases.py`, the pull's filter, then `set_state` | `PULL_RESPECTS_READY`, `START_RESPECTS_READY` |
| a person's `set_state` (`PSET`) | not stopped (docs/adr/0104) | admits no model |
| any other write of `tasks.state_id` (`RAW`) | trigger `tasks_start_guard`, migration 0088 | `START_RESPECTS_READY`, `NEVER_STARTED` |
| a write of `tasks.actual_start` (the schedule writers, the timer) | trigger `tasks_start_guard`, migration 0088 | `STAMP_RESPECTS_READY`, `NEVER_STARTED` |
| removing or changing a dependency, deleting or dropping its predecessor | triggers `task_dependencies_release_guard`, `tasks_release_guard`, migration 0088 | `RELEASE_IS_A_PERSONS`, `NEVER_STARTED` |
| a hard delete of the predecessor | triggers `tasks_delete_hold_note`, then `tasks_delete_hold_check` at the commit, migration 0088 | `RELEASE_IS_A_PERSONS`, `NEVER_STARTED` |
| realignment (`REALIGN`) | `services/workflow.py`, `counterpart_state` | `REALIGN_KEEPS_WAITING` |
| saving a workflow | `services/workflow.py`, `_awaits_start`; two CHECK constraints | `AWAITS_NEVER_CLOSES` |

`core/tests/test_awaits_start.py` exercises each against the database, and
`test_the_start_guard_judges_every_way_into_work_at_the_raw_door` the
trigger alone. Perturbations of the theory, each leaving what it names
unproved: the trigger judging only a move out of a waiting state
(`START_RESPECTS_READY`, `NEVER_STARTED`); the stamp judged only in a
waiting state (`STAMP_RESPECTS_READY`, `NEVER_STARTED`); the release guard admitting every write
(`RELEASE_IS_A_PERSONS`, `NEVER_STARTED`); the release guard skipping a
successor in the bin (`RELEASE_IS_A_PERSONS`, `NEVER_STARTED`); "the same flag"
removed from `CP` (`REALIGN_KEEPS_WAITING`, `START_RESPECTS_READY`,
`NEVER_STARTED`).

## Slice 8: a step applied once (`Idempotency.sym`, task 3aa8edfe)

Claim: an executor's write under a step key is applied at most once,
whatever sequence of keyed writes, repeats, closings of the task's round of
verification and steps of the lease the task goes through
(`AT_MOST_ONCE`). The state is the task's lease rows (Lease.sym's), the
round (`tasks.check_round`), and per key whether the hub keeps a claim on
it and how many times a write under it was applied. A key is a row of the
unique index on (workspace, actor, key), and the round it names is fixed by
its text (`kr`, universally quantified).

The slice refines Lease.sym. A keyed write, first call or repeat, is
admitted by Lease's `WRITES`, the rule of migration 0098 that
`claim_step` calls (`task_write_refuse_lost`) before it reads the claim, so
the refusals of possession are Lease's theorems applied, not stated again:
a worker that lost the task is neither answered a repeat nor let apply a
first call (`LOST_KEYED_REFUSED`, from `LOST_WRITE_REFUSED`), and neither
is one presenting the fence of an ended possession
(`STALE_FENCE_KEYED_REFUSED`, from `STALE_FENCE_WRITE_REFUSED`). A key of
a round that has closed is never applied again
(`CLOSED_ROUND_KEYED_REFUSED`), which would be the second effect
`AT_MOST_ONCE` excludes. The call that closes its own round (a verdict out
of the checking station, a reopen: the last call of every verification
run) is one step with its claim (`IKCLOSE`), and the closing round's claims
stay until the next round closes, so that call repeated is answered
(`CLOSING_CALL_ANSWERED`); a key two rounds old is answered no more
(`OLD_ROUND_KEYED_REFUSED`). The lease's steps (`LSTEP`) are steps here
(`IPOSSESS`), interleaved with the writes in any order.

Invariant (`IINV`): at most one effect per key; a key with its effect is
claimed or names a closed round; a claim names the current round or the
round just closed.

**Assumption: each step is atomic.** A keyed write is one transaction: the
claim (`INSERT ... ON CONFLICT DO NOTHING` on the unique index), the write
and the answer kept with the claim commit or roll back together, and a
second transaction with the key is refused while the first is in flight (a
transaction-scoped try-lock on the key) and reads what the first left once
it ended.
The code discharges it on MCP by opening the tool's session in the wrapper
that claims (`step_key_arg`), and on REST by claiming in the session's
opening (`deps._tenant_scope`) and keeping the answer before the
function-scoped session exits (`step_keys.StepKeyRoute`). The tests below
that notice when it does not: the concurrent repeats on MCP, and the
answer that fails to be kept on REST, which takes the effect with it.

| operation | code (2.6) | the invariant | test |
|---|---|---|---|
| the first call under a key, admitted by possession and the round, claimed with its effect (`IAPPLY`) | `services/idempotency.py`, `claim_step`, `record_step`; `mcp/step_key_arg.py`; `api/step_keys.py`, `deps._tenant_scope` | kept (`ISTEP_KEEPS`) | `test_step_keys.py::test_concurrent_repeats_apply_once`, `test_rest_step_keys.py::test_a_repeated_write_applies_once_and_answers_the_first_answer`, `test_rest_step_keys.py::test_the_kept_answer_and_the_effect_commit_together` |
| a repeat, of the current round or the one just closed, answered the kept answer, nothing applied (`IREPLAY`) | the same | kept (`ISTEP_KEEPS`) | `test_rest_step_keys.py::test_a_repeated_write_applies_once_and_answers_the_first_answer`, `test_rest_step_keys.py::test_a_repeated_update_is_answered_not_refused_by_its_version` |
| the round closes, the claims of the rounds before it deleted (`ICLOSE`) | migration 0100, `tasks_check_round`, `trg_tasks_step_keys_end` | kept (`ISTEP_KEEPS`) | `test_step_keys.py::test_a_key_ends_with_the_round_after_its_own_and_cannot_be_applied_again` |
| the first call under a key that closes its own round, claimed, applied and closing in one transaction (`IKCLOSE`) | the same, with `claim_step` and `record_step` | kept (`ISTEP_KEEPS`) | `test_rest_step_keys.py::test_a_verifier_repeating_the_call_that_closes_its_round_is_answered` |
| a step of the lease (`IPOSSESS`) | Lease.sym's steps; no lease operation touches a claim | kept (`ISTEP_KEEPS`) | `test_step_keys.py::test_a_resumed_executor_is_answered_without_a_second_effect` |
| any sequence of them from a new task | | at most one effect per key (`AT_MOST_ONCE`) | `test_step_keys.py::test_concurrent_repeats_apply_once` |

| claim | code (2.6) | test |
|---|---|---|
| `LOST_KEYED_REFUSED` | `claim_step`, calling `task_write_refuse_lost` before the claim | `test_step_keys.py::test_a_repeat_by_a_worker_that_lost_the_task_is_refused`, `test_rest_step_keys.py::test_a_repeat_by_a_worker_that_lost_the_task_is_refused_not_answered` |
| `STALE_FENCE_KEYED_REFUSED` | the same, reading `X-Mycelium-Lease-Fence` | `test_rest_step_keys.py::test_a_keyed_write_with_the_fence_of_an_ended_possession_is_refused` |
| `CLOSED_ROUND_KEYED_REFUSED` | `claim_step`, the round check: no claim inserted for a round other than the current one | `test_step_keys.py::test_a_key_ends_with_the_round_after_its_own_and_cannot_be_applied_again` |
| `OLD_ROUND_KEYED_REFUSED` | `trg_tasks_step_keys_end`, deleting the keys of the rounds before the closing one | `test_step_keys.py::test_a_key_ends_with_the_round_after_its_own_and_cannot_be_applied_again` |
| `CLOSING_CALL_ANSWERED` | the same trigger, keeping the closing round's keys; `store` refusing to keep an answer for a claim that is gone | `test_rest_step_keys.py::test_a_verifier_repeating_the_call_that_closes_its_round_is_answered` |

What the model leaves out: the refusals that change nothing (another
request under the key, 422; a first call still in flight, 409; a malformed
key), writes without a key, the answer kept with a claim, when a request
is compared (on REST a body is compared by a digest taken as the write
reads it, a JSON body in the canonical form MCP's arguments are compared in,
so a streamed upload's repeat is refused or answered after its body is
read, `idempotency.step_answer`, and before anything is applied),
and which surface a call came through (the operation is digested with the
request, so the same key on two surfaces is another request, a refusal).

Changes to the model that stop a proof, measured on 2026-12-16: a first
call admitted without the round check (`kr x = IRND a` out of `IAPPLY`)
stops `ISTEP_KEEPS`, `AT_MOST_ONCE` and `CLOSED_ROUND_KEYED_REFUSED`; a
repeat admitted without possession (`WRITES` out of `IREPLAY`) stops
`LOST_KEYED_REFUSED` and `STALE_FENCE_KEYED_REFUSED`; a keyed close that
loses its own claim (`~ICL b x` in `IKCLOSE`, the trigger as it was first
written) stops `CLOSING_CALL_ANSWERED`, and with it the proof of
`ISTEP_KEEPS` as written (which uses the claim; the invariant itself would
still hold, the key's round having closed), and the theorems that rest on
it, `AT_MOST_ONCE` among them.

## Slice 9: the contract as a commitment (`Close.sym`, task 7e6e9af5)

Claim, in three parts appended to `Close.sym`, proved from the same three
axioms as the rest of the theory.

**The round no other worker can check goes to a person.** Slice 4 refuses an
author's close; it does not say what happens when every worker that could
close is an author. The dual (`NEEDSP`, the round needs a person; `FRESH`,
every principal that can check, `pr`, has a credential that did not work in
the round) is proved exact: a non-author worker exists for every checking
principal if and only if the round does not need a person
(`NO_OTHER_GOES_TO_PERSON`), a round that needs one is closed by no model
(`NEEDSP_CLOSES_NOTHING`), and a model's move whose principal nobody named
makes the round one (`RU_NEEDS_PERSON`). In the code, `pr` is the view
`task_checking_principals` (members who are not guests, and assistants) and
the dual is the second branch of `task_rounds_needing_person`, both migration
0104: a round in which every checking principal worked with no worker of its
own is listed, so it waits for a person rather than sitting in the station.

**The contract is a commitment.** Each attempt (`tasks.check_round`) is a
commitment (`cmt`: its state, the revision frozen, the revision in force,
who edited it after the detach, whether a person did, whether an author
did), moved by `CSTEP` over the operations of the code: the detach at the
take freezes the contract (`CDETACH`); an edit by a person (`CEDITP`) or by a
model (`CEDITM`, whose guard refuses an author while the attempt is live);
a close (`CCLOSE`) only from detached, by a worker that did not edit it;
a person's close from detached or pending (`CPCLOSE`); a send-back
(`CBACK`); an escalation and its answer (`CESCALATE`, `CRESOLVE`); expiry
and termination. The invariant (`CINV`) holds of every step
(`CSTEP_KEEPS`) and every run (`CRUN_KEEPS`), and from it: a close finds the
contract as frozen, or changed by a person or by a worker that is not the
closer, and never by an author (`CONTRACT_FROZEN`); violated is entered only
from detached (`VIOLATED_ONLY_FROM_DETACHED`); an ending state has no exit
(`TERMINAL_IS_FINAL`, `TERMINAL_STAYS`).

**The verdict has two lists.** A check's report (`VCHK`) carries the
results of the contract's assertions and the attacks, separately. A move
that closes work (`VEND`) is refused when an assertion failed
(`FAILED_CHECK_NEVER_CLOSES`), was inconclusive
(`INCONCLUSIVE_NEVER_CLOSES`) or, of those the closer must cover, was not
reported (`UNCHECKED_NEVER_CLOSES`); when an attack did not exit exactly as
it expected (`ATTACK_EXIT_EXACT`); when a criterion the round changed (a
test, a gate, a measurement's configuration) is unjudged or judged gaming
(`CRITERION_CHANGE_JUDGED`). Nothing else is refused: an attack expected
red that exits red closes (`EXPECTED_RED_ATTACK_CLOSES`). The guard refines
slice 4's (`VEND_REFINES_CEND`), so a command that examined nothing still
stops the close (`VERDICT_ZERO_COUNT_NEVER_CLOSES`). The set the closer must
cover (`cn`) is every assertion for a model closing as done, none for a
person, whose close is the person's judgment; the criteria to judge
(`crit`) are the changed paths `contracts.is_criterion` matches, for a model.

| operation | code (2.6, task 7e6e9af5) | the invariant | test |
|---|---|---|---|
| the take outside a station detaches the attempt (`CDETACH`) | `services/task_leases.py`, `_insert_lease`; `services/contracts.py`, `detach` | kept (`CSTEP_KEEPS`) | `test_task_contract.py::test_the_take_freezes_the_contract_and_the_base`, `test_task_contract.py::test_violated_only_from_detached_and_terminal_is_final` |
| a revision after the detach (`CEDITP`, `CEDITM`) | `services/contracts.py`, `revise`, `_frozen_for` | kept (`CSTEP_KEEPS`) | `test_task_contract.py::test_contract_frozen_no_author_revises_and_no_editor_closes` |
| a close, a send-back, an escalation and its answer, a final state that closes nothing (`CCLOSE`, `CPCLOSE`, `CBACK`, `CESCALATE`, `CRESOLVE`, `CEXPIRE`, `CTERMINATE`) | `services/tasks.py`, `set_state`; `contracts.end_check`, `end_by_move`; trigger `task_commitments_follow_escalation`; trigger `task_commitments_transition`, migration 0104 | kept (`CSTEP_KEEPS`) | `test_task_contract.py::test_violated_only_from_detached_and_terminal_is_final` |
| any sequence of them | the same | kept (`CRUN_KEEPS`) | `test_task_contract.py::test_violated_only_from_detached_and_terminal_is_final` |

| claim | code (2.6, task 7e6e9af5) | test |
|---|---|---|
| `NO_OTHER_GOES_TO_PERSON`, `NEEDSP_CLOSES_NOTHING`, `RU_NEEDS_PERSON` | views `task_principal_work`, `task_checking_principals`, `task_rounds_needing_person` (migration 0104); `authorship.round_needs_person`; `task_leases.assert_may_close` | `test_task_contract.py::test_no_other_goes_to_person` |
| `CONTRACT_FROZEN` | `contracts.revise`; `contracts.check_close`, the closer's own revision refused | `test_task_contract.py::test_contract_frozen_no_author_revises_and_no_editor_closes` |
| `VIOLATED_ONLY_FROM_DETACHED`, `TERMINAL_IS_FINAL`, `TERMINAL_STAYS` | trigger `task_commitments_transition`, migration 0104 | `test_task_contract.py::test_violated_only_from_detached_and_terminal_is_final` |
| `FAILED_CHECK_NEVER_CLOSES` | `verifications.check_report`, the assertions' loop | `test_task_contract.py::test_failed_check_never_closes` |
| `INCONCLUSIVE_NEVER_CLOSES`, `UNCHECKED_NEVER_CLOSES` | the same; `contracts.check_close`, the coverage | `test_task_contract.py::test_inconclusive_and_unchecked_never_close` |
| `ATTACK_EXIT_EXACT`, `EXPECTED_RED_ATTACK_CLOSES` | `verifications.check_report`, the attacks' loop | `test_task_contract.py::test_attack_exit_exact_and_an_expected_red_closes`, `test_task_contract.py::test_the_registers_red_closes_rewritten_in_two_lists_close` |
| `CRITERION_CHANGE_JUDGED` | `contracts.check_close`, `contracts.is_criterion`; `verifications.check_report`, gaming | `test_task_contract.py::test_criterion_change_judged` |
| `VEND_REFINES_CEND`, `VERDICT_ZERO_COUNT_NEVER_CLOSES` | `verifications.check_report`, `counted_nothing` over every command a close rests on | `test_task_contract.py::test_verdict_zero_count_never_closes` |

What the model leaves out: what a checker's report says against what it
ran (the exit codes are reported, not observed; a reopen measures the
difference, slice 4's record); the paths a round changed, reported by the
checker against the frozen base rather than computed, since the server
holds no repository; and a model behind a second worker opened as another
principal, which slice 4 does not see either.

## Slice 10: capabilities (`Capability.sym`, task fe7a2393)

A capability is a grant: one act on one object, minted by a person's session
or by an agent's credential, and used by whoever holds its bearer. The state
is the clock, the authority (each person, membership, assistant and
credential: on or off, the instant it has been on since,
`authority_since`, its expiry; and of each credential its person and the
assistant bound to it), the grants, and the requests with the effects
committed under each grant. The authority's changes, the mints and the steps
of any number of requests are steps of one system, interleaved in any order,
and each step takes the clock one instant on. Which acts are single-use
(`su`), which are reserved to a person (`rs`), which of those a person may
delegate (`dl`), and whether a restarted source is dated when its row is
written or at any instant up to then (`P`) are universally quantified.

Claims:

- a single-use grant has at most one effect (`SPENT_ONCE`, task e80237da);
- a request is accepted only with a grant whose minter is live at that
  instant (`ACCEPTED_MINTER_LIVE`, task 70138d5e), a grant is minted only by
  a live minter (`MINT_NEEDS_LIVE`), and every committed effect went through
  such a state, the one it was spent in (`EFFECT_PASSED_LIVE`);
- a reserved act done by an agent was done with a grant a person's session
  minted, for that act, that object, and a delegable act, usable and its
  person live when it was spent (`RESERVED_ACT_COVERED`); a grant an agent's
  session minted covers none (`AGENT_GRANT_COVERS_NOTHING`). A person's
  grant for a delegable act can be used by an agent, so neither holds for
  want of a case (`DELEGATED_ACT_LANDS`). This is a contract for task
  cfde7634, whose code does not exist.

**Reading and spending are two steps.** A request reads its bearer
(`KREDEEM`), and spends the grant later (`KSPEND`), reading it again, with
its row held until it commits its effect (`KCOMMIT`) or ends with none
(`KABORT`). The second of two requests with one grant is refused whether the
first is open or committed (`SECOND_SPEND_REFUSED`). The protocol the code had
before, which wrote and then discarded whether the grant's update matched a
row (`DISCARDS`), commits two effects under one grant when two requests read
the bearer before either writes (`DISCARDED_SPEND_LANDS_TWICE`).

**What the minter is.** `RESTS` lists the rows `capability_usable` reads:
the person and their membership of the grant's workspace, and, when an agent
minted it, the credential, its person, and its assistant if one is bound. The
check there was before task 70138d5e (`OLD_USABLE`) read the credential only,
and only while its id was on the row: it passes a grant whose assistant was
just deactivated or whose credential was just deleted
(`OLD_CHECK_ADMITS_A_DEAD_MINTER`).

**The code keeps a grant down through every lapse.** ADR-0108 and the
migration say more than claim 2: the minter live *without a break* since the
mint, so that a reactivation or a narrowing ends every grant made before it.
That is a theorem when a restarted source is dated at the instant its row is
written (`UNBROKEN_SINCE_MINT`, `RESTART_ENDS_GRANTS`, both with `P` true),
and the code dates it so, with `clock_timestamp()`. It used to date it with
`now()`, the start of the transaction that writes it: a transaction that
began before a mint and wrote after the mint committed dated the restart
before the grant, so a grant refused while its assistant was off was usable
again after the reactivation (`START_STAMP_REVIVES`), and a grant minted
before a scope key was taken away was still usable after
(`START_STAMP_OUTLIVES_NARROWING`). Both were reproduced on the database on
2026-12-21 at 5d3e4e0e by the two tests of `test_capability_theory.py` named
below, which pass since the triggers read the wall clock. Claim 2 does not depend on it: it holds for either date.

| operation | code (2.6, tasks 70138d5e and e80237da) | the invariant, or the theorem | test |
|---|---|---|---|
| a source goes off: a person or an assistant deactivated, a membership ended or made guest, a credential revoked (`AOFF`); comes back (`AON`); is restarted while on: an assistant loses a scope key or changes owner (`ARESTART`); a credential's expiry moves (`AEXPIRY`), or its person, assistant or scope does (`AREBIND`) | migration "a capability lives on its minter's authority": `users_authority_since`, `ai_assistants_authority_since`, `memberships_authority_since`, `agent_tokens_authority_since` | what is accepted after it: `ACCEPTED_MINTER_LIVE` | `test_capability_lives_on_minters_authority.py::test_a_grant_minted_just_before_the_deactivation_is_refused_just_after`, `test_capability_lives_on_minters_authority.py::test_a_member_made_guest_and_back_does_not_get_their_grants_back`, `test_capability_lives_on_minters_authority.py::test_a_scope_key_taken_away_takes_down_the_grants_made_before`, `test_capability_lives_on_minters_authority.py::test_pushing_out_an_expiry_that_has_not_passed_keeps_the_grants`, `test_verify_capabilities_r2_attacks.py::test_b_a_token_given_another_authority_takes_down_its_grants` |
| a credential deleted, its id emptied on its grants (`KDELETE`) | the same migration, `capability_tokens.minted_by_agent` and `capability_usable`; `ON DELETE SET NULL` | the same: `ACCEPTED_MINTER_LIVE` | `test_capability_lives_on_minters_authority.py::test_deleting_the_assistant_takes_down_what_it_minted` |
| the mint, dated by the start of its transaction, who minted read from the session (`KMINT`) | `services/capability_tokens.py`, `mint`; trigger `capability_tokens_born_usable` | kept (`KSTEP_KEEPS`) | `test_verify_capabilities_r2_attacks.py::test_a_an_insert_dated_in_the_future_does_not_outlive_a_lapse` |
| a revocation, which waits for an open spend (`KREVOKE`) | `capability_tokens.revoke`; trigger `capability_tokens_keep_identity` | kept (`KSTEP_KEEPS`) | `test_capability_lives_on_minters_authority.py::test_a_spend_or_a_revocation_is_not_undone_by_a_write` |
| a request reads its bearer and compares the act and the object (`KREDEEM`) | `capability_tokens.authenticate`; `api/deps.py`, `_capability_or_bearer` | kept (`KSTEP_KEEPS`) | `test_attachment_capability_upload.py::test_a_token_minted_for_one_task_does_not_open_another` |
| the spend, on a row no open transaction holds, and the commit of its effect (`KSPEND`, `KCOMMIT`) | `capability_tokens.spend` (`FOR UPDATE SKIP LOCKED`, `capability_usable` read again), called by `_capability_or_bearer` in the session the route works in | kept (`KSTEP_KEEPS`) | `test_capability_spent_once.py::test_two_uploads_in_flight_together_with_one_token_land_once` |
| a request that ends with no effect (`KABORT`) | the same session, rolled back | kept (`KSTEP_KEEPS`) | `test_capability_spent_once.py::test_an_upload_that_fails_after_writing_leaves_the_token_for_the_retry` |
| a multi-use read, which spends nothing (`KSERVE`) | `api/deps.py`, `attachment_read_ctx` | nothing moves; `ACCEPTED_MINTER_LIVE` | `test_verify_capabilities_attacks.py::test_d_a_multi_use_read_works_twice_then_dies_with_the_person` |
| an act done with no grant (`KDIRECT`), a reserved one by a person only | `api/deps.py`, `_confine_agent`: a reserved route refuses an agent | contract, task cfde7634 | |
| any sequence of them from a workspace with no grant | the same | kept (`KRUN_KEEPS`), so at most one effect per grant (`SPENT_ONCE`) | `test_capability_spent_once.py::test_a_burst_with_one_token_is_served_once` |

| claim | code (2.6, tasks 70138d5e and e80237da) | test |
|---|---|---|
| `SPENT_ONCE` | every single-use dependency of `api/deps.py`, through `_capability_or_bearer` | `test_capability_spent_once.py::test_a_burst_with_one_token_is_served_once` |
| `SECOND_SPEND_REFUSED` | `capability_tokens.spend`, which raises | `test_capability_spent_once.py::test_the_spend_raises_rather_than_answers`, `test_attachment_capability_upload.py::test_a_concurrent_second_use_of_a_streaming_capability_is_refused_at_once` |
| `DISCARDED_SPEND_LANDS_TWICE` | the code before task e80237da, and the break the test was seen failing under | `test_capability_spent_once.py::test_two_uploads_in_flight_together_with_one_token_land_once` |
| `ACCEPTED_MINTER_LIVE`, `OLD_CHECK_ADMITS_A_DEAD_MINTER` | `capability_usable`, `member_authority_since`, `agent_token_authority_since` | `test_capability_lives_on_minters_authority.py::test_a_grant_minted_just_before_the_deactivation_is_refused_just_after`, `test_capability_lives_on_minters_authority.py::test_deleting_the_assistant_takes_down_what_it_minted` |
| `EFFECT_PASSED_LIVE` | the same, read by `spend` in the transaction of the effect | `test_capability_theory.py::test_a_spend_reads_the_minter_again_after_the_bearer_was_accepted` |
| `MINT_NEEDS_LIVE` | trigger `capability_tokens_born_usable` | `test_capability_lives_on_minters_authority.py::test_a_mint_by_a_minter_that_is_off_is_the_credentials_refusal` |
| `UNBROKEN_SINCE_MINT`, `START_STAMP_REVIVES` | the four `*_authority_since` triggers, dated by `clock_timestamp()` | `test_capability_theory.py::test_a_reactivation_opened_before_the_mint_does_not_bring_the_grant_back` |
| `RESTART_ENDS_GRANTS`, `START_STAMP_OUTLIVES_NARROWING` | the same | `test_capability_theory.py::test_a_narrowing_opened_before_the_mint_takes_the_grant_down` |
| `RESERVED_ACT_COVERED`, `AGENT_GRANT_COVERS_NOTHING`, `DELEGATED_ACT_LANDS` | none yet: contracts for task cfde7634, declared in `untested.sh` | |

**The contract for a delegation.** What the code of task cfde7634 has to
make true, in the terms of the model: a request asking for a reserved act is
accepted with a grant only if a person's session minted it (the mint's own
trigger decides that, `capability_tokens.minted_by_agent`) and the act may be
delegated; it goes through the same reading and the same spend, so it is
single-use, dies with its person's authority, and is revoked like any other;
and no path serves a reserved act to an agent without spending a grant, a
multi-use read included. Until then every reserved act is refused to a
capability, whoever minted it. A request that presents a grant counts as an
agent's, as the code counts it. The model does not say to whom a delegation
is given, nor that it can carry more than one use: the task leaves both to be
decided.

**Assumed, and what discharges it.**

- The spend reads the grant's row and marks it in one step that no other
  request interleaves with. The code does it in one update statement over a row it
  has locked. The burst and the two uploads made to meet are the tests that
  notice when it does not.
- The spend and its effect commit together or not at all. The dependency
  spends in the session the route writes in. With the spend committed in a
  session of its own, the two retry tests of `test_capability_spent_once.py`
  go red (measured on 2026-12-21).
- A mint and a change of its authority do not interleave: the trigger takes
  the person, membership, assistant and credential rows `FOR SHARE` before it
  reads them. `test_capability_lives_on_minters_authority.py::test_a_mint_waits_for_a_lapse_in_flight_and_is_refused_by_it`
  is the test.
- `capability_usable` reads the authority's rows in one instant. It reads
  them in three statements, each with its own snapshot; a source switched off
  between two of them, after it was read, is a lapse just after the
  acceptance rather than before it.
- Every request that has an effect under a single-use grant spends it.
  Every such route takes its session from `_capability_or_bearer`; nothing
  in the model finds a route that does not.
- The runs start with no grant. The database starts every source's
  authority at the instant of the migration that introduced it, so every
  grant that existed before it is refused, as one that never existed would
  be: what no trigger recorded before the migration (a lapse and a return)
  cannot revive it. Starting the authority at the source's `created_at`
  instead revived such grants for all four sources; the third check of task
  70138d5e reproduced it, in `test_verify_cap_r3_lapse_before_the_deploy.py`.

Preconditions the proofs were seen to need, each taken out of the model on
2026-12-21: without a free row at the spend, `KSPEND` no longer keeps the
invariant; without the refusal of an agent's grant for a reserved act,
`KREDEEM` no longer does; with a restarted source dated at any instant,
whatever `P`, the two lemmas that carry the unbroken claim, on a source that
comes back and on one that is restarted, fail.

What the model leaves out: that the bearer is unguessable and stored as a
digest; the assistant's scope on the route, which `_confine_agent` checks
against the minter's current scope; the worker a grant writes as; the row
level security; a grant's expiry brought forward, which no service does; a
revocation that finds the row held waits, and is not a step until the
transaction ends. An effect already spent when its minter lapses commits
(ADR-0108, Limits): the theorems place the minter's life at the spend and
not at the commit. Instants are whole and every step has its own; the code
reads each, a restart and an expiry alike, on the wall clock of the
statement (`clock_timestamp()`). It compared expiries with `now()`, the start
of the transaction, until the check of this slice found a spend and a mint
accepted after the expiry they began before (2026-12-21,
`test_verify_fe7a2393_r1_attacks.py`).
