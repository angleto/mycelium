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

On 2026-12-20, in production, the same person ended a wait at the first
attempt, closed the task, opened it again and could not put the wait back:
the first version of this record offered the undo only on the page that had
ended it, and listed this as a limit.

## Decision

1. **A dependency carries its reason.** `task_dependencies.reason`, at most
   500 characters, asked of whoever sets one on every surface and refused when
   blank (`dependency.reason`). NULL means "set before reasons were recorded"
   and is shown as that. The migration writes no reason on existing rows.
2. **Who set it, and when, is read from the activity log**, under the
   dependency's id, and says whether it was a person or an agent
   (`caller.classify`). It covers the dependencies that already exist.
   **Who put one back is said beside it**, from the latest `restore` entry
   under the same id: a wait that was ended and put back keeps its author,
   date and reason, and names who brought it back, when, and whether an agent
   did. Whoever may set a dependency may put one back, an agent included.
3. **Removing is undone by putting the same row back.** Removing writes the
   row to `removed_dependencies` in the same transaction;
   `connections.restore_dependency` takes it out and inserts it again under
   the same id, with its type, lag, reason and date. It is checked as a new
   one is: `dependency.exists` when the same one was set again meanwhile,
   `dependency.cycle` when it would now close a cycle. A refusal consumes
   nothing. Both acts take the row out in one statement, so of two calls at
   once one has it and the other is told there is none. The database refuses
   a model's removal of a hold in that statement, before anything is kept.
4. **`held_back_by` says the wait and not only the predecessor.** Each entry
   has the dependency's id, the task waited for with its title and state, the
   reason, who and when, and who put it back. One reader,
   `services/waits.py`, answers it for a task, a list, a lease, the
   Connections panel, the dependency list and the decision page.
5. **The same words everywhere.** The held task says it at the top of its page
   with the way to stop waiting beside it; a list row and a board card carry a
   badge; the graph, the decision page and the terminal (`task show`, `graph`,
   `wait`, `unwait`, `rewait`) use the same sentence, with the waiting task
   first. The type codes are not shown to a person.
6. **Ending a wait is confirmed and can be undone.** The confirmation names
   both tasks and says what happens: the task can start, it still waits for N
   others, or nothing changes because this one was not holding it. Each wait
   ended on a page keeps its own undo until it is closed, since a mistake is
   often seen after the next one. The undo of the latest one stays in view
   wherever the page is scrolled to, above those of the earlier ones: the row
   that ended the wait can be far down a long list.
7. **A wait ended is put back from where waits are met, after the page is
   gone.** The undo lasts as long as the page that ended the wait; the list of
   ended waits does not. It stands in the Connections panel of both tasks,
   which the task's window shows as its page does, and on the graph page for
   the whole workspace. Each row says, in the past tense, which task waited
   for which, why, who set it, who ended it and when, with "put back" beside
   it; putting back is confirmed as ending is, in the same words, and says
   whether the wait would hold the task now. One reader,
   `waits.ended` (`connections.ended_waits`: `GET /dependencies/ended`, MCP
   `list_ended_dependencies`, `task show` in the terminal), the latest ended
   first, in pages of at most 100. Who ended it is the latest `delete` entry
   of the log under the dependency's id, as who set it is the `create` one;
   when is the row's `removed_at`, written by the same act.
8. **An ended wait stays listed while it can be put back as it was** and is
   the latest of its kind: until it is put back, the same wait (both tasks,
   one type) is set again or ended again later, or one of its tasks is
   erased. A task in the bin hides it until the task is restored. The rows
   left out of the list are kept, so that an undo still open on a page is
   refused with `dependency.exists` and not told that nothing is there. No
   row is pruned by age. The case that asked for the list was a mistake noticed
   after leaving the page, and nothing measured says how late a mistake
   stops mattering; what keeping costs is measured below, and it does not
   grow with the age of the rows.
9. **A person sets FS or SS.** "Until it finishes" and "until it starts" keep
   a task from starting. FF and SF bind planned dates (ADR-0004) and hold no
   start, so offered as a wait they would read as one that does nothing. REST
   and MCP still accept them for the scheduler, and the web shows the existing
   ones as what they are. The graph page no longer changes the type with a
   click, which deleted the dependency and made another without its lag.
10. **An answer ends a wait only by carrying the act.** An escalation's option
   can already name `tasks.release_dependency_hold`, which runs in the
   answer's transaction as the person's. An option without an act says, on the
   web and in the notification, that it records the answer and changes nothing
   by itself. Refusals of a hold's release tell the agent to carry the act.
   The decision page names the wait from the same reader, in the language the
   person chose (`users.language`).
11. **A description does not declare a dependency.** The tools that write one
   say so, and the task's page reads them from the graph.

An agent still ends no hold by itself: the guards of ADR-0113 and the
person-only act are unchanged.

## Alternatives rejected

- **Refusing an agent that puts back a wait a person ended.** The same agent
  can set the same dependency anew with `add_dependency`, and it then holds
  the task just the same (a test does both). The refusal would move the act
  to a tool that leaves no trace of the person's removal. Naming the agent
  leaves the person able to see it and end the wait again.
- **Naming whoever put it back as the author.** The reason and the date are
  the first author's, and would read as the other's words.
- **An author column on the dependency.** Empty for all 384 existing ones,
  while the log names their author; and a second place for the same fact.
  The same holds for who ended one: the `delete` entry names them already.
- **Pruning ended waits after some days.** No measurement gives the number,
  and a wait pruned is a mistake that cannot be undone any more, the defect
  the list exists to remove. A row costs about 300 bytes, and the read of one
  task's list does not depend on how many the workspace keeps.
- **The undo kept across pages instead of a list.** It would still be lost on
  a reload, on another device and in the terminal, and it shows only what this
  page ended.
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

- On a list of 1500 tasks with 400 waits that hold, each put back twice, and
  100 000 other log entries, reading what holds each task takes 73 to 89 ms
  (medians of 15, two runs, in both orders). The same read without who put it
  back takes 50 to 69 ms, and the one before this decision, which returned
  ids only, 26 to 33 ms. The statement itself goes from about 14 to 25 ms; the
  rest is building the objects. An earlier measurement here had the first read
  slower than the second; it did not repeat and is withdrawn.
- Passing the ids as one array, unnested, against one parameter per task and
  `= ANY(array)`: 111, 199 and 1127 ms on one earlier run. The machine was
  loaded: the ratios count, not the absolute values.
- Two simultaneous removals of one dependency, through `DELETE
  /dependencies`, the Connections panel, one of each, and a confirmed proposal
  against a removal, five times each: one succeeds and the other answers 404
  (or 409 for an answer that lost). Before the single statement, each of the
  four met a 500 on the key of the kept row.
- Four simultaneous restores of one dependency, five times over: one succeeds
  each time, three answer 404, and one dependency exists after.
- Ended waits, with 5000 kept in a workspace of 1500 tasks and 100 000 other
  log entries (medians of 15, two runs, loaded machine): a page of 20 for a
  task with 50 ended takes 15 to 26 ms, for a task with a few 11 to 15 ms; a
  page of 20 for the whole workspace 53 to 92 ms, of 100 50 to 79 ms. Joining
  the log before choosing the page took 235 to 290 ms for the workspace's
  page of 20, so the page is chosen first. Kept, a row takes about 300 bytes
  with its indexes.

## Limits

- `held_back_by` changes from a list of ids to a list of objects. No client in
  this repository read it; an outside one that did has to follow.
- The undo beside an end lasts as long as the page. After it, the wait is put
  back from the list of ended waits, which the person has to scroll to: the
  top of a task says what holds it, not what was ended on it.
- The workspace's list of ended waits sorts every kept row to choose a page,
  without an index on `removed_at`: measured above at 5000 rows. Should a
  workspace keep many more, an index on `(org_id, removed_at)` is the remedy.
- Putting a wait back on a task that started meanwhile restores the
  dependency and holds nothing, since a start is not undone; the confirmation
  says so.
- The lag stays a number of minutes in the panel. No dependency in the
  measured workspace has one.
- The terminal speaks English, as the rest of it does.
