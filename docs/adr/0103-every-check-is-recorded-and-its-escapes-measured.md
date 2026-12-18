# ADR-0103: Every check is recorded, and the defects that escape it are measured

Status: Accepted (2026-12-07, by Angelo on note e36ebfd8, section 4; task
17559804, project mycelium, branch 2.6; migration 0061).
Relates to: [ADR-0102](0102-a-model-closes-work-it-did-not-author.md) (who
closes from a station), [ADR-0063](0063-possession-is-not-state.md) (the
worker and the lease), [ADR-0068](0068-one-operation-registry-for-rest-and-mcp.md)
(one operation on every surface).

## Context

ADR-0102 made one adversarial checker that did not do the work enough to
close it. Whether that is enough was left to measure: the share of what a
check closed that comes back. On 2.6 nothing could measure it. A close left
one audit row naming the worker; nothing said which model the worker ran on
(`agent_workers` held who opened it, a label, a session, a retry key and
dates), what the checker ran, why a check failed, or what it cost, and a
reopen was not tied to the check it proved wrong.

## Decision

**One row per check that ends** (`task_verifications`), written by
`tasks.set_state` when a task leaves a checking station for a state that is
not one (`services/verifications.record`). The outcome is read from the flags
of the state entered, never its name: a closing state is `done`,
`duplicated` or `wontfix` by its `close_evidence`, any other state is `todo`.
A station to another station, or a final state that closes nothing, ends no
check and writes nothing. A person's check is recorded too: it is the
configuration the others are compared with.

The row holds what the server sees and what the checker says, kept apart:

- seen: the caller's class, identity and worker; the model and provider the
  worker declared when it was opened (`agent_workers.model`, `.provider`,
  new; a retry of the opening with the same `operation_id` never writes
  them, so a worker cannot name a model after the checks it made); the authors of
  the round by the close guard's own predicate (`task_leases.round_author`,
  now taking a column so the list and the guard are one statement) and
  their declared models, or, when a model nobody can be named for worked in
  the round, no author and `authors_known` false (ADR-0102: listing every
  worker of the workspace recorded a checker as an author of the work it
  checked, sixth verification); the time the checker held the task;
- said: the commit checked, the acceptance commands with their exit codes,
  the cause of a failure in a closed set (`spec`, `implementation`, `gate`,
  `tool`), and the cost in tokens and credits, reported on the possession the
  move ends (`task_leases.cost_tokens`, `.cost_credits`, new). A sixth
  cause, `realigned`, is the server's alone: a change of project or of
  workflow that takes the task out of a checking station without closing
  it is recorded as a send-back with that cause (ADR-0104), and a checker
  naming it is refused (`cause_is_the_servers`);
- the decision a close cited: `decision_id`, a person's recorded decision
  (ADR-0102), with who decided.

Copies, not references, of the models: the record reads the same after a
worker is gone.

**A model sending work back names the cause.** Refused without it
(`task.check_report_invalid`, reason `cause_missing`); a close naming one is
refused, and so is a report on a move that ends no check or a cost on a
possession that is not the caller's. Refused rather than dropped: a caller
told it recorded something that was not written would count on it.

**A reopen is written on the check that closed the round**
(`reopened_at`, `reopened_by_identity_id`, `reopen_cause`), and the move's
audit row names it (`reopens_verification_id`), whoever made the move: a
person's or an agent's `set_state`, and `realign_state` when a change of
workflow or project takes closed work back to a state that does not end it.

**A person changing the workflow is a reconfiguration, not an escape.**
When the realignment that reopens the work was caused by a person or the
system, the reopen is recorded with cause `reconfiguration`, and the rate
leaves that close out, from the work closed and from the work reopened: the
person changed what "closed" means, which says nothing about the check. The
reconfigurations are:

- a workflow edited, or made the default (`workflow.update_workflow`,
  `set_default_workflow`);
- a project given another workflow (`workflow.set_project_workflow`);
- the task moved by a person to a project whose workflow is another
  (`tag_assignment.set_structural`, cause `project_moved` in the audit
  row).

A reopen by a move, and a realignment a model caused by moving the task to
another project, have cause `reopen` and are counted: only a person edits a
workflow, and a model's move of the task is work, not configuration.
Decided by the coordinator of the sixth verification of task 17559804, and
the person's move of project listed by the seventh; before the sixth, every
realignment that reopened work counted against the check that had closed
it.

**The rate is a query** (`verifications.escape_rates`, operation
`tasks.escape_rates`): per configuration (checker class, model, provider,
and whether the checker's model is one of the authors'), the work closed and
the share reopened. Served with the task's own record (`tasks.checks`) on
REST (`GET /tasks/checks`, `GET /tasks/escape-rates`), MCP (`task_checks`,
`check_escape_rates`), the CLI (`mycelium task checks`, `mycelium task
escapes`) and the web app.

**A reading of the record is a script** (task 80a7b696): the checks of the
whole workspace in a window (`tasks.check_log`: `GET /tasks/check-log`, MCP
`task_check_log`, `mycelium task check-log`), the moves that say when work
entered the station and who took it (`tasks.moves` over the rows of
docs/adr/0102: `GET /tasks/moves`, MCP `task_moves`, `mycelium task moves`)
and the history of possessions in a window (`since` on `GET /tasks/leases`,
`GET /tasks/{id}/leases` and `task_leases_list`; `mycelium task leases
--history`). Each pages by its own keyset. `scripts/verification_wait.py`
reads them through the CLI's JSON and prints how long work waited in the
station and where it went, so the next reading re-runs it rather than
rebuilding a sequence of calls from prose.

## Consequences

- Every surface that moves a task carries `report` and `cost`
  (`set_task_state`, `POST /tasks/{id}/state`, `mycelium task to --sha --ran
  --cause --tokens --credits`), and every surface that opens a worker
  carries `model` and `provider`.
- An agent that sends work back without a cause is refused where it was
  accepted. Its instructions say so.

## What it does not cover

- A declared model is not a proven one; a worker that declares none is
  counted apart (`same_model` null), never guessed.
- The commit, the commands and the cost are what the checker says. The
  server checks their shape, not their truth.
- A reopen is the only escape it sees. A defect found in use and fixed under
  another task, or by a commit naming this one, does not reopen it and is
  not counted; a reopen for a reason that is not a defect is counted,
  except a person's change of workflow (`reconfiguration`).
- Checks before migration 0061 are not in the record: nothing then wrote
  what a row asks for.

## Amendment (2026-12-18): a check that examined nothing is a failure

Task 24fd10b4. An acceptance command reports, beside its exit code, how many
elements it examined (`checked_count`: tests run, files scanned, rows
compared), and not how many it found: a search with no hit over 120 files
examined 120. It is optional, because many commands count nothing and every
command recorded before it has none; a negative one is refused by the
schema.

**A close does not rest on a check that examined nothing.** A move into a
state that closes work carrying a command whose count is 0, or a test runner
whose exit code says that no test ran (pytest and `python -m unittest` exit 5,
"no tests ran"), is refused with `task.check_counted_nothing`, naming the
command, whoever closes and whichever closing state it is. A send-back may
carry one: it is the failure it reports. The predicate is one function
(`services/verifications.py`, `counted_nothing`), and the theory proves the
guard over it (`theory/Close.sym`, `ZERO_COUNT_NEVER_CLOSES`,
`NOTHING_RAN_NEVER_CLOSES`, `COUNTED_MAY_CLOSE`).

What it does not cover: the count is what the checker says, like the rest of
the report. A runner that exits 0 or 1 on an empty selection (cargo test, go
test, vitest) is caught only by the count its checker reports. A nonzero exit
code is not refused on a close: in the checks recorded from 2026-12-01 to
2026-12-18, 90 commands on closes exited nonzero by design (controls
expected to fail, a mutant's red run, a search expected to find nothing),
so the exit code alone does not say a check failed, while a count of zero
does.

Rejected: requiring `checked_count` on every command of a close, which
refuses every command that counts nothing (a merge-base check, a format
check) and every client written before it; and reading "no tests ran" from
the runner's output, which the report does not carry and the server would
have to trust as text.

## Alternatives rejected

- **Reading the record back from the audit log.** It has the move and the
  worker, none of what the checker said, and no tie from a reopen to a
  check; rebuilding one from it would be the estimate this replaces.
- **A cause optional for a model.** The measure and the escalation of a
  specification defect (task f17b0650) read the cause; an optional one is
  one agents leave out.
- **The outcome as the name of the state entered.** A workflow is
  configuration and names its states as it likes; the flags are the
  contract.
