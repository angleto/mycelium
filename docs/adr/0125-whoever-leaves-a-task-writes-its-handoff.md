# 0125 Whoever leaves a task writes its handoff

What a worker says to the next one when it leaves a task, where it is
written, who attributes it, and which exits a model is refused without it.

- Status: proposed 2026-12-18
- Amends: [0063](0063-possession-is-not-state.md) (a model gives a task back
  only with a handoff), [0102](0102-a-model-closes-work-it-did-not-author.md)
  (entering a checking station takes one),
  [0119](0119-a-rule-restarts-a-session-at-a-successful-boundary.md) (the
  handoff of a restart has this form)

## Context

Whoever takes a task reconstructs what happened to it. Commits, checks,
moves and comments are in the hub; what a session knows and the hub does not
(what it meant to do next, what was decided in a conversation, its doubts,
the state of the environment) went into a file on one machine or was lost.

Read by hand, such a file of 155 lines was about one third residue with no
place in the hub, and that residue was mostly known state of the environment
with the command that reads it again (a cluster stopped, a worker scaled to
zero), not effects in flight. So the handoff needs a section for it, and the
command matters more than the state: the state is stale by the time it is
read.

## Decision

1. **A part of the work note, not a record.** The handoff is a part of the
   task's work note whose body has five headings: done (each thing with its
   proof by reference: commit, command and exit code, number of the
   contract's assertion), remaining, decided, doubts, and outside the hub
   (each effect or resource with its state when written and the command that
   reads it again). The shape is what makes it a handoff, in any language of
   the catalogue and any order; writes to the hub do not belong in it.
   `services/work_handoff` is the one place that writes, recognises and reads
   it.
2. **Attributed by the database.** Who wrote it and when is the activity row
   of the part's creation, which carries the worker of the call
   ([0115](0115-every-write-by-a-model-names-its-worker.md)). No column and no
   migration: every fact the rule reads was already recorded.
3. **A model does not leave without one.** Moving a task into a checking
   station, releasing it, and closing the worker that holds it are refused
   (`task.handoff_missing`) to a model that has written no handoff of its own
   in this round. The round is `tasks.check_round`: it ends when the work
   leaves a checking station or is reopened. A person is not asked, nor is
   the server: a preemption, an expired lease, a session a person closes and
   a hosted execution that ends are not the worker leaving. Nor is an
   escalation refused: it carries the request the person decides
   ([0122](0122-a-question-to-a-person-is-a-record-answered-from-any-interface.md)),
   and nothing may stand between an agent and returning a task to a person.
4. **Closing the worker counts.** It gives back everything the worker holds,
   so leaving it out would have made it the way around the rule.
5. **A partial handoff is the same thing written earlier.** It can be written
   at any moment, and each call adds one. The last is what the next worker
   reads, whichever round it is of, whether the lease it was written under
   was released or expired.
6. **Outside the hub is read first.** The operation that reads a handoff and
   the block a task's context carries (`work_handoff.context_block`) put that
   section first, with the instruction to read each state again after
   checking that the command only reads.
7. **Surfaces.** `tasks.handoff_get` and `tasks.handoff_write` on the
   operation registry (REST `/tasks/handoff`, MCP `task_handoff_get` and
   `task_handoff_write`, CLI `mycelium task handoff` and `mycelium task
   handoff-write`). The hosted models write it too (`write_handoff` in a
   dispatched run, `write_task_handoff` in the assistant), since they are
   asked for it. The agent instructions and the restart of 0119 name it.

## Consequences

- The CLI calls as an agent, so `mycelium task verify` needs
  `mycelium task handoff-write` first. A move takes the task for itself when
  the worker did not hold it, and a refused move could no longer give that
  hold back, so it is asked for the shortest lease there is.
- A task with several notes linked as its work note made opening the work
  note fail; it now opens the oldest.
- A worker that writes a handoff and goes on working can leave with the one
  it wrote. The rule asks for one per worker and round, and what the checker
  finds missing from it is a finding.

## What it does not cover

- A session that dies, or that is taken off the task by expiry, writes
  nothing: what is left is its last partial handoff, if it wrote one.
- A crash during an effect outside the hub. A record written before each such
  effect is designed only if the measured frequency of crashes asks for it.
- The truth of what is written.

## Alternatives rejected

- **A table of handoffs, or columns on the part.** A second place for a text
  that has one, and a second attribution beside the one the database already
  writes on every row.
- **Asking at every renewal.** A lease lives with its worker's activity, so a
  renewal is not a moment of the work.
- **One per possession.** A task changes state by ending its possession, so
  one worker doing one piece of work would be asked for it more than once.
- **A server record that each step has begun.** Writes to the hub are atomic
  with the key of their step; it would only serve effects outside the hub,
  which this section names and whose crash is the limit above.
- **Exempting a possession in which nothing was written.** It is the one the
  next worker can tell least about, and "nothing done" is one line.

## Amendment (2026-12-21, task 210eddd0): a handoff records its task

Decision 2 said every fact the rule reads was already recorded. One was not:
whose handoff a part is. A handoff was found by looking in every note linked
to the task, and a note is linked to as many tasks as link it. Two tasks
working from one design note both wrote their handoffs into it; each read
back the one written last, and a model could leave one task with the other's
handoff, because the gate asked only whether the worker had written one in
those notes.

- **The task stands in the activity row of the part's creation**, beside who
  wrote it and when (decision 2): the task the handoff is written for, or,
  for a part given the shape any other way, the one task its note was linked
  to as `artifact` when it was added. The reading and the gate ask for that
  row and for nothing else.
- **Every part has that row, because one function inserts parts**
  (`note_part_rows.insert_part`) and writes it. Until the third round of this
  task the first part of a note, saved with the note's text, had none, so a
  handoff typed as the body of the task's own work note was nobody's. A note
  created for a task is linked to it before its text is saved, and an edit
  that links and writes links first. A part put back, from the bin or from a
  revision, keeps the task its creation named; the row of its return names
  none.
- **A part whose row names no task is nobody's handoff, for good.** It stays
  readable as a part. The links of today do not decide: when a task is purged
  or unlinked, the one left alone on the note would inherit a handoff that
  was never its own, and leave with it.
- **A handoff of no task is told, not passed over.** The case is ordinary: a
  note opened on its own, saved, linked to the task afterwards, and a handoff
  typed in it. Its part is older than the link and stays nobody's, but
  whoever typed it takes it for handed over. So the refusal at the gate, what
  `tasks.handoff_get` answers and the context a taker gets each name the note
  and the part, say why it is not read as the task's, and ask for it to be
  written again if it is. They stop once the task has a newer handoff of its
  own. The editor itself does not say it: the text is saved as it is typed,
  long before it has the form of a handoff.
- **A handoff is written into a note of the task alone**, the oldest one the
  caller may write, or a new one: a design note other tasks work from is not
  the place for one task's state.
- **The parts already there**, in notes and in the bin, are attributed by
  migration 0111, which adds a row to the log, from the records of their
  writing: the task the note was linked to alone at that instant, or the one
  of its tasks whose lease the writing worker held. A task purged by emptying
  the bin before the write no longer counts as linked: the log has both
  instants. A first part with no row of its own is dated by its note's row of
  the same transaction, when there is one. A part edited since is weighed at
  its insert, not at the edit, as the service does with a new one: the log
  does not say which edit made it a handoff. The rest are nobody's, and told as
  above: a note then of several tasks whose writer held none or more than one
  of them; the same where one of them has been purged since, its leases with
  it; a note then of one task alone, where another once linked there had been
  purged before with its project, with its client or by the retention of the
  bin, none of which the log dates for the task; a note then linked to no
  task; a part no row dates. A handoff that is only in a revision of its note
  is not looked at, and brought back it is nobody's. A link made before links
  were logged and gone since is not seen.

Rejected. The first three were run on the purge of a task, an unlink and a
part shaped by hand (`core/tests/test_work_handoff.py`); the others were
reasoned from the schema and not run:

- **A column on `work_handoff_bases` emptied by the purge** (`ON DELETE SET
  NULL`): a part that had an owner reads as one that never did.
- **The row deleted with the task** (`CASCADE`): the same.
- **The same column with no foreign key**: holds for a handoff that was
  written, and not for one shaped by hand, which has no row there.
- **An explicit state beside the column**: the same limit, and a second value
  to keep in step with the first.
- **Naming the task when the note is linked, or when the handoff is typed**,
  for a part added before: in the first case the link would claim whatever
  the note held, another task's work included, and in the second a part that
  was nobody's while its note had two tasks would go to the one left by an
  unlink at the next correction of a comma.
- **Only writing into the task's own note**: any note can be linked to a
  second task afterwards, and the work note opened by default is the oldest
  linked, shared or not.

The cost of the log: an id in `jsonb` that no constraint checks, and that may
name a task that is gone. Nothing asks for a task that is gone.
