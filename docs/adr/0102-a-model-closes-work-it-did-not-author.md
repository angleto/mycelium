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

A worker is an **author** of the round if it handed the task into the
station it is in, or if it held a lease on the task in this round outside a
station, or if a lease taken in this round outside a station with no worker
was taken with a credential that has the key of the one the worker was
opened with, keyed as `agent_workers.belongs_to` keys a worker: an
assistant's by its identity (`task_leases.holder_identity_id` against
`agent_workers.opened_by_identity_id`), any other token by itself
(`holder_token_id` against `opened_by_token_id`). The last clause came from
the verification of this decision: without it an agent could work with no
worker (`resolve_holder` admits it), hand the task in, open a worker on the
same credential and close its own work, which ADR-0072's guard refused for
the missing handoff. Keyed by the token alone it was escaped by rotating
the assistant's secret between the work and the close (second
verification). Work done with no worker cannot be told apart by session,
so every worker of that assistant is an author of the round. A person's
lease carries no token and makes no worker an author. `task_leases.round_author` is that predicate, one SQL clause. The
close and the station queue of `pull` both use it, so a worker is not
offered work it could not close.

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
`@` in its own text, or is written on a note whose text named the task with
`@` when the person wrote the comment (ADR-0096: a bare code or a chip is
not naming it). Both texts are read by the extractor and resolver the
projection of references uses. The note is read from its recovery history
(`entity_revision`, written by every change to its parts): the snapshot of
the last revision that ended before the comment. A history that cannot say
(nothing before the comment, or an editing window open across it) is a
refusal. Any other comment is refused (`decision_not_about_the_task`): the
verification of this decision closed a task as `wontfix` citing "ok,
thanks" on an unrelated one, and the second one closed a task citing a
person's "ok" on a note an agent extended with the task's name afterwards.
The comment itself counts as it reads at the close, and the activity row
keeps that text (`decision_text`), so a later edit changes neither. Migration 0060 sets
`duplicate_of` on `duplicated` and `person_decision` on `wontfix` in each
default workflow where they close work, and adds the arcs `verify→wontfix`
and `verify→duplicated` where `verify` is a station. Naming evidence the
target does not ask for, or naming it on a move that closes nothing, is
refused (`task.close_evidence_invalid`): a silently ignored id would read
as recorded. The close's activity row records what was named.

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
  whose credential did none of it with no worker (work read as holding the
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
  with `@`, in the comment or in the note it is written on.
- A note is not accepted as a person's decision: there is no proof yet that
  a note was written by a person in the sense ADR-0066 gives a comment.
  A comment on a note is accepted.
- Migration 0060's downgrade keeps the arcs and the rewritten descriptions:
  removing an arc a task may have crossed would break its history.
