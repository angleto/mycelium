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
2. **Attributed by the database.** Who wrote it and when is an activity row
   of the part, which carries the worker of the call
   ([0115](0115-every-write-by-a-model-names-its-worker.md)). The same row
   says whose handoff it is: see the amendment of 2026-12-21. There is no
   column for either.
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
   the fields a task's context quotes (`work_handoff.context_entries`) put
   that section first, with the instruction to read each state again after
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

## Amendment (2026-12-21, task 210eddd0): a handoff is of one task

As first written, decision 2 held that every fact the rule reads was already
recorded. One was not: whose handoff a part is. It was looked for in every
note linked to the task, and a note is linked to as many tasks as link it. Two
tasks working from one design note both wrote their handoffs into it; each read
back the one written last, and a model could leave one task with the other's.

Nor is it settled when the part is added. A part is added as a plan and edited
into a handoff later, by which time its note may serve another task. What has a
task is the text, from the write that makes it a handoff.

- **The question is asked when a text takes the shape, and answered once.**
  The write that gives a part's text the five headings it did not have records
  the task the handoff is written for; when the writer names none, the only
  task the note is linked to as `artifact` at that moment; when there is none
  or more than one, nobody. A write that keeps the shape records nothing, so a
  handoff corrected by hand stays whose it was. One that removes the shape
  records nothing either: what is not a handoff is read from the text. One that
  gives it back is a new answer. Links, unlinks, purges, a merge and the bin
  change no text and no answer.
- **The answer is an activity row of the part**, action `handoff`, appended in
  the transaction of the write, beside the row of the write itself and by the
  same caller. The reading and the gate ask for that row and for nothing else.
  Its `n` counts the answers of the part, under the part's lock, and the
  highest is in force: `ts` is one for a whole transaction, and a part's
  version is not raised by an edit of the note's body. Its `at` is the clock at
  the write and says which of a task's handoffs, in different parts, is the
  latest.
- **It is no act of anybody.** No reader of the log takes it for a touch, an
  event or an edit: the ones that pick actions do not name it, and the ones
  that count every row find beside it the row of the write, with the same
  caller and instant.
- **One module writes the text of a part** (`note_part_rows`), and a test
  searches the source for any other. A call that links a note and writes its
  text links first.
- **A handoff put back from a revision is whose it was.** The snapshot of a
  note carries, for each part, `handoff`: the id of the row in force. Putting
  the text back repeats that row with its first writer and its first `at`, so
  today's links do not claim it, an old handoff does not pass a newer one, and
  who restores it has not written one. The id is looked up as an answer of the
  same part in the same workspace. When it is not one, when the part was purged
  after it, or in a snapshot taken before the id was there, the text put back
  is nobody's. A text that a restore leaves as it was keeps its answer,
  unless the snapshot names an earlier one.
  Only the restore reads the key. What else reads a snapshot, the notes a
  handoff was written on (0126) and the endpoint that shows a revision, reads
  the ids and texts beside it or passes it on whole; nothing exports or imports
  revisions.
- **A handoff of nobody is told, not passed over.** Whoever typed it takes it
  for handed over. The refusal at the gate, what `tasks.handoff_get` answers
  and the context a taker gets name the note and the part, say why it is not
  read as the task's, and ask for it to be written again if it is. They stop
  once the task has a newer handoff of its own. The editor does not say it.
- **The tool writes into a note of the task alone**, the oldest one the caller
  may write, or a new one: a design note other tasks work from is not the place
  for one task's state.
- **The parts already there**, in notes and in the bin, are given a row by
  migration 0111, from what the log dates. A part not written since its insert
  is of the one task its note was then linked to, or of the one of its tasks
  whose lease the writing worker held. A part written since is of the task its
  note was linked to alone at every moment from the insert to the last write,
  because the log does not say which write made it a handoff. The rest are
  nobody's, and told as above; the migration lists the cases. Read over the API
  on 2026-12-21, production had 97 handoffs in 888 parts of 426 notes, archived
  ones included and the bin not: none had been written since its insert, so the
  stricter rule for those costs nothing there, and the only two in a note of
  several tasks are left to the lease.

What it does not cover: **a handoff overwritten in one write by the text of
another task's handoff keeps the shape, and so its task.** Nothing in the text
names a task, and the server cannot tell this from a correction. The first task
keeps a handoff whose text is not its own: whoever takes it reads the second's
state as its own, and the worker who wrote the first can still leave. The
second task has none: its worker is refused, and is not told of this part,
which is not nobody's. Written with the tool, or in a part of its own, a
handoff does not meet this case.

Rejected:

- **The task its note had when the part was added.** This was the rule until
  the fourth check of the task: a plan added for one task and edited into the
  handoff of a second was read as the first's, whose worker could leave with
  it, while the second was refused.
- **The tasks linked today.** When a task is purged or unlinked, the one left
  alone on the note inherits a handoff that was never its own.
- **Asking the links at every edit.** A comma corrected after an unlink would
  give a handoff that was nobody's, or another's, to the task that is left.
  Asking only when the text takes the shape does not: that correction keeps it.
- **Naming the task when the note is linked.** The link would claim whatever
  the note held, another task's work included.
- **A column, on the part or on `work_handoff_bases`.** With a foreign key, the
  purge of the task makes a part that had an owner read as one that never did,
  or deletes the row; without one it is the activity row again, less who and
  when. A handoff shaped by hand has no row in that table at all.
- **Asking who overwrote it**, to close the limit above: a correction may come
  from another worker too, and a person's edit names none.
- **Only writing into the task's own note.** Any note can be linked to a second
  task afterwards.

The cost of the log is an id in `jsonb` that no constraint checks and that may
name a task that is gone. Nothing asks for a task that is gone.
