# ADR-0129: A wait between tasks says why, and ending one can be undone

Status: Proposed (2026-12-20; task fe7fa7e7, project mycelium, branch
clear-waits; migration 0108). Amends
[ADR-0113](0113-a-state-says-whether-work-has-started.md) (what `held_back_by`
carries). Relates to [ADR-0004](0004-deterministic-scheduler.md) (the four
dependency types), [ADR-0077](0077-one-way-to-connect-two-things.md) (the
Connections panel), [ADR-0104](0104-a-task-returns-to-a-person-as-a-decision.md)
(an escalation's options) and
[ADR-0115](0115-every-write-by-a-model-names-its-worker.md) (who wrote a row).

## Context

On 2026-12-19 a person needed three attempts to remove one dependency in
production:

- a finished task sat in `todo`. Its description said it had no predecessor;
  the graph said it had one. Nothing on its page said it was waiting;
- an agent asked, in an escalation, whether to remove the dependency. The
  person answered yes. The dependency stayed: the option carried no act, so
  the answer recorded a decision and ran nothing;
- on the graph page the person removed the wrong row. Two rows began with the
  title of the predecessor they shared, the button was at the end of the row,
  and there was no confirmation and no way back. The dependency was rebuilt
  from the logs of old sessions.

Measured the same day in that workspace: 384 dependencies, of which 364 FS,
13 FF, 7 SS and no SF, none with a lag; 223 share their predecessor with
another one. No dependency said why it was there.

## Decision

1. **A dependency carries its reason.** `task_dependencies.reason`, at most
   500 characters, asked of whoever sets one on every surface and refused when
   blank (`dependency.reason`). NULL means "set before reasons were recorded"
   and is shown as that. The migration writes no reason on existing rows.
2. **Who set it, and when, is read from the activity log**, under the
   dependency's id, and says whether it was a person or an agent
   (`caller.classify`). It covers the dependencies that already exist.
3. **Removing is undone by putting the same row back.** Removing writes the
   row to `removed_dependencies` in the same transaction;
   `connections.restore_dependency` takes it out and inserts it again under
   the same id, with its type, lag, reason and date. It is checked as a new
   one is: `dependency.exists` when the same one was set again meanwhile,
   `dependency.cycle` when it would now close a cycle. A refusal consumes
   nothing.
4. **`held_back_by` says the wait and not only the predecessor.** Each entry
   has the dependency's id, the task waited for with its title and state, the
   reason, who and when. One reader, `services/waits.py`, answers it for a
   task, a list, a lease, the Connections panel and the dependency list.
5. **The same words everywhere.** The held task says it at the top of its page
   with the way to stop waiting beside it; a list row and a board card carry a
   badge; the graph, the decision page and the terminal (`task show`, `graph`,
   `wait`, `unwait`, `rewait`) use the same sentence, with the waiting task
   first. The type codes are not shown to a person.
6. **Ending a wait is confirmed and can be undone.** The confirmation names
   both tasks and says what happens: the task can start, it still waits for N
   others, or nothing changes because this one was not holding it. The undo
   stays in view wherever the page is scrolled to: the row that ended the
   wait can be far down a long list.
7. **A person sets FS or SS.** "Until it finishes" and "until it starts" keep
   a task from starting. FF and SF bind planned dates (ADR-0004) and hold no
   start, so offered as a wait they would read as one that does nothing. REST
   and MCP still accept them for the scheduler, and the web shows the existing
   ones as what they are. The graph page no longer changes the type with a
   click, which deleted the dependency and made another without its lag.
8. **An answer ends a wait only by carrying the act.** An escalation's option
   can already name `tasks.release_dependency_hold`, which runs in the
   answer's transaction as the person's. An option without an act says, on the
   web and in the notification, that it records the answer and changes nothing
   by itself. Refusals of a hold's release tell the agent to carry the act.
9. **A description does not declare a dependency.** The tools that write one
   say so, and the task's page reads them from the graph.

An agent still ends no hold by itself: the guards of ADR-0113 and the
person-only act are unchanged.

## Alternatives rejected

- **An author column on the dependency.** Empty for all 384 existing ones,
  while the log names their author; and a second place for the same fact.
- **Marking a dependency removed in place.** Every reader, the readiness
  predicate and two database functions would each have to leave it out, and
  forgetting one holds a task back for a dependency nobody sees.
- **Undoing from the activity log.** The log is append-only, so a reason kept
  there could not be erased with its task.
- **Undoing by creating a new dependency.** It loses the author, the date and,
  for an old one, the fact that the reason was never recorded.
- **Guessing from its text that an option promises a removal.** A guess that
  misses leaves the person where they were on 2026-12-19; saying what an
  option without an act does is true of all of them.
- **Keeping the codes as an advanced choice.** 20 of 384 dependencies use
  them, and the one that holds a start (SS) is kept in words.

## Measured

- On a list of 1500 tasks with 400 waits and 100 000 log entries, reading what
  holds each task takes 111 and 122 ms (median of 15, two runs) against 168
  and 198 ms for the read it replaces, which returned ids only. With one
  parameter per task it took 199 ms, with `= ANY(array)` 1127 ms. Read on a
  loaded machine: the ratios count, not the absolute values.
- Four simultaneous restores of one dependency, five times over: one succeeds
  each time, three answer 404, and one dependency exists after.

## Limits

- `held_back_by` changes from a list of ids to a list of objects. No client in
  this repository read it; an outside one that did has to follow.
- An undo is offered where the wait was ended, until it is
  closed or the page is left. After
  that the dependency can be put back with its id, which the terminal prints
  and the activity log keeps, but no page lists what was removed.
- `removed_dependencies` keeps a row until it is put back or one of its tasks
  is erased. Nothing prunes it.
- Putting a wait back on a task that started meanwhile restores the
  dependency and holds nothing, since a start is not undone.
- The lag stays a number of minutes in the panel. No dependency in the
  measured workspace has one.
- The terminal speaks English, as the rest of it does.
