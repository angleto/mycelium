# ADR-0124: A task's contract is a commitment, and a verdict has two lists

Status: Proposed (2026-12-18; task 7e6e9af5, project mycelium, branch
contract-commitment; analysis in the hub's note ec3b4c22). Amends
[ADR-0102](0102-a-model-closes-work-it-did-not-author.md) (a round no worker
other than an author can check goes to a person) and
[ADR-0103](0103-every-check-is-recorded-and-its-escapes-measured.md) (the
record of a check carries the contract's assertions and the attacks as two
lists). Relates to [ADR-0104](0104-a-task-returns-to-a-person-as-a-decision.md)
(an inconclusive assertion is a question about the specification).

This record decides what "done" means for a task, when that meaning is fixed,
and what a check reports against it.

## Context

Measured on the hub's record of checks (`task_check_log`, read 2026-12-18):
of the 77 closes models made from 8 to 16 December 2026, 40 carried at least
one acceptance command that did not exit 0, 75 of their 204 commands (72
exiting 1, 3 exiting 2). Each was a check the checker expected to fail (a
mutant killed, a `grep` finding nothing), and nothing in the record said so:
an expected red and a failure closed over had the same shape. The one list of
commands could not tell them apart, and nothing refused a close that rested on
a red exit.

The acceptance of a task was prose in its description. Any member, the model
that did the work included, could rewrite it between the take and the check,
and the checker read whatever it said at the time of the check. A test or a
gate's configuration changed by the round was checked by the test or the gate
it had changed.

And a round in which every principal of the workspace that can check worked
with no worker of its own (a hosted run, a Telegram turn) left no worker that
was not an author: the close refused every model, and nothing told a person,
so the task sat in its checking station.

## Decision

1. **A task has a contract.** Numbered assertions, each binding an
   acceptance command (passing when it exits 0, read by the server) or
   declared a judgment (decided by the checker), and optional sections (goal,
   scope, io, data, edge cases, constraints, non-changes). It is a sequence
   of revisions, appended and never rewritten (`task_contract_revisions`,
   migration 0104), each attributed to a person, a model under its worker, or
   the server. A task a person wrote in prose has the contract of one
   judgment: the acceptance its description states, written by the server
   from the description as it reads at the take.
2. **A model takes only a task with a contract** (`contracts.ready`): one
   with a revision, or a person's prose. The queue does not hand it any
   other, and a take is refused with `task.contract_missing`.
   A task is created with its contract in the same call (`contract` on
   `POST /tasks` and `create_task`, `--command` and `--judgment` on
   `mycelium task add`), and created without one is not refused: its answer,
   every list and the start of a session say `not_takeable:
   contract_missing`. Each reason the queue skips a task by is one clause
   (`services/takeable`) read by the queue and by those readers. Whose prose
   it is, is read from the credential of the call on every surface (task
   34b9f3e4: over REST an agent's task was recorded as its person's, and
   handed out on its prose).
3. **Each attempt is a commitment** (`task_commitments`, one per
   `tasks.check_round`), after Meneguzzi, Telang and Singh (AAAI 2013):
   conditional from the first revision, detached by the first take outside a
   checking station, then satisfied by a close, violated by a send-back,
   pending while an escalation is open, expired when the attempt ended with
   nobody having taken it, terminated by a final state that closes nothing or
   by a person's send-back of work a person was being asked about. A trigger
   admits only these transitions, refuses any exit from an ending state and
   any rewrite of what the detach froze.
4. **The detach freezes the contract**, the base commit and the repository
   the take names (`base_sha`, `repository` on `task_lease_acquire`,
   `task_pull`, the REST lease routes and `mycelium task to`). A later
   attempt of the same round keeps the first base; a take naming another is
   refused. After the detach, an author of the round does not revise the
   contract (`task.contract_frozen`), nor a worker holding the task in a
   checking station; a person does, and so does any other worker, which then
   does not close that attempt (`task.check_contract_editor`).
5. **A verdict has two lists.** `assertions`: the check of each assertion of
   the contract in force, by number, with no expected outcome declared: a
   command assertion's outcome is its exit code's, a judgment's is the
   checker's, and either may be inconclusive. `attacks`: mutants,
   perturbations and absence checks, each with the exit code it must
   produce, exactly, and a mutant with the clean run of the same command on
   the delivery. A close is refused when an assertion failed or was
   inconclusive, when a model closing as done leaves one unreported, when an
   attack did not exit as expected, when a command in `commands` exited
   other than 0 (an expected red is an attack and says so), and when a
   command it rests on examined nothing. A send-back with an inconclusive
   assertion names cause spec, which returns the task to a person.
6. **The base's tests are rerun, and a changed criterion is judged.** When
   the attempt froze a base commit, a model's close reports the sha it
   checked, the base's tests rerun on the delivery (each green) and the paths
   the round changed. Each test, gate or measurement configuration among
   them (`contracts.is_criterion`) is judged by the checker, legitimate or
   gaming; gaming never closes, and after two send-backs since a person last
   decided a legitimate change carries a reason of 40 characters or more.
7. **Completeness informs.** The contract's completeness, of eight (the
   seven sections and an acceptance somebody wrote), is shown with it and
   refuses nothing.
8. **A round no other worker can check waits for a person.** The view
   `task_rounds_needing_person` also lists a round in which every principal
   that can check (a member who is not a guest, an assistant) worked with no
   worker of its own: it is listed among what waits for a person, and no
   model closes it.
9. **Surfaces.** `tasks.contract_get`, `tasks.contract_set` and
   `tasks.contract_history` on the operation registry (REST `/tasks/contract`,
   `/tasks/contract-history`; MCP `task_contract_get`, `task_contract_set`,
   `task_contract_history`; CLI `mycelium task contract`,
   `mycelium task contract-set`); the check report's new fields on every
   surface that carries it (`--assert`, `--attack`, `--report-file` on the
   CLI); the record of a check (`task_checks`) returns them.

theory/Close.sym proves the three parts (theory/README.md, slice 9):
`NO_OTHER_GOES_TO_PERSON`, `CONTRACT_FROZEN`, `VIOLATED_ONLY_FROM_DETACHED`,
`TERMINAL_IS_FINAL`, `FAILED_CHECK_NEVER_CLOSES`, `CRITERION_CHANGE_JUDGED`
and the lemmas around them.

## Consequences

- Every close by a model reports the check of each assertion of the
  contract, the one judgment of a prose task included. A checker that ran
  commands only now reports `assertions` as well.
- A red exit on a close is an attack with its expected code, or the close is
  refused. The 40 closes of the register rewritten in the two lists close;
  as recorded, each is refused (`test_task_contract.py`).
- A model-written task with no assertions is not taken by a model until
  somebody writes its contract.
- A round worked only through hosted executions in a one-member workspace
  now waits for the person instead of its station.
- What it does not cover: the exit codes are reported, not observed, and the
  changed paths are reported, not computed (the server holds no
  repository); a reopen measures the first (ADR-0103's escape rate). A model
  behind a second worker opened as another principal is not seen, as in
  ADR-0102. A gate implemented in a file with an ordinary name is a criterion
  only when the checker lists it.

## Alternatives rejected

- **A verifier-declared expected outcome on each command** (`expect: pass` or
  `fail`): the checker would declare what its own evidence means, so a
  failure closed over is one word away from an expected red. Splitting the
  contract's assertions, whose outcome the server reads, from the attacks,
  whose exact code is declared before it is compared, removes the word.
- **Freezing the description's text instead of a structured contract**: it
  keeps the prose a checker cannot report against by number, and a prose
  acceptance cannot say which command decides it.
- **Refusing a contract or a take below a completeness threshold**: the
  score measures how much a contract says, not whether what it says is
  right, and a short contract of one command can be complete for its task.
- **Computing the changed paths on the server**: it would need the
  repository, which the hub does not hold and should not.
