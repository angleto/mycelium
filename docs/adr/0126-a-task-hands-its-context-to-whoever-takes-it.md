# 0126 A task hands its context to whoever takes it

What a worker is given when it takes a task, which function composes it, what
it gets after a send-back, and what happens when it does not all fit: since
the amendment at the end, it is cut, never given past the budget.

- Status: proposed 2026-12-19
- Amends: [0025](0025-work-orchestration-resource-scheduling.md) and
  [0121](0121-a-run-executes-in-a-client-of-the-hub.md) (a handoff between
  tasks is read and consumed at the take),
  [0125](0125-whoever-leaves-a-task-writes-its-handoff.md) (a handoff records
  what it was written on)

## Context

A worker that takes a task rebuilds its context call by call: the task, its
contract, the comments of the last check, the handoff, the memory. What it
does not think of asking for it does not know, and the two things it misses
at the highest price are why the work came back and a step that was started
and never answered.

Two readings decided the shape.

State does not come from a search. A recall by similarity returns the first
few notes; a finished step that is not among them reads as still to do, and
is done again. The state of a task is in its own tables.

The handoff of a round that failed helps some readers and harms others. On
the bench this follows, it raised a new session that also had the notes it
was written on (0.584 to 0.727) and lowered one that had not (0.916 to
0.825); marking it as unverified did not help. It is one synthetic bench, so
the rule below is measured again in use.

## Decision

1. **One function.** `task_context.compose_task_context` composes the context
   of a task as one text. `task_pull` and `task_lease_acquire` return it on
   REST, MCP and the CLI (`include_context`: on for a model, off for a person
   who does not ask), and whatever else starts a session on a task calls the
   same function.
2. **The last send-back first, whole, past any budget**: cause, commit, what
   the check ran, what did not pass, the checker's comments, and the sentence
   that the reader's own notes may be out of date. A close that was reopened
   counts as one. One thing comes before it: a person's decision that the task
   is not to be done, while it stands
   ([0102](0102-a-model-closes-work-it-did-not-author.md), amendment of
   2026-12-25), since no send-back is to be answered then.
3. **The handoff of the failed round depends on the reader.** The session that
   wrote it gets the reason and a pointer. Any other session gets the handoff
   only together with the notes it was written on, both whole, or neither,
   and the context says which and why. A checker always gets the whole handoff
   of the round it checks.
4. **A handoff records what it was written on**: the revision of the work note
   and the memories it names (`memory_ids`), in `work_handoff_bases` (migration
   0105). The notes are given as they stood then. If one was deleted since, or
   none was recorded, the notes are not available and rule 3 leaves the
   handoff out.
5. **State from the tables, and the next step named by code.** Checklist,
   steps claimed in the round and what they answered. A step key claimed with
   no outcome is named as the next thing to do, with the key to repeat it
   under. Memory is asked only for constraints and lessons, and a memory that
   cites the task itself is left out.
6. **What finished predecessors hand over is read once.** The take marks the
   handoffs it showed as consumed in its own transaction. One left out for the
   budget stays pending, and a take that returns no context consumes nothing.
7. **A budget in tokens** (`task_context_budget_tokens`, 8000), estimated from
   the text. The send-back, the step to do next and a checker's handoff are
   whole even past it. Everything else fits, is cut, or is left out, and the
   answer lists what was, why, and the call that returns it. (Amended below:
   no piece goes past the budget, and the list is charged with the text.) What changes
   least comes first, so that two takes share a prefix a provider can cache.
8. **Others' text is data.** Each piece is framed with its author and date,
   the frame's own markers are taken out of it, and short fields are quoted
   on one line (`services/quoting`).

## Consequences

- A take answers with up to 8000 tokens more, which the session then carries.
  A caller that only wants the lease says `include_context=false`; the CLI
  does when a move takes the task for itself.
- A handoff written before migration 0105 has no recorded notes. After a
  send-back a new session is told so and is given the call that reads it.
- A retry of a take whose answer was lost finds the handoffs consumed. Sent
  with a step key it is answered the first answer.

## What it does not cover

- Text inside a frame can still persuade a model. The frame says whose it is;
  it is not a defence from injection.
- A claim with no outcome is not normally left behind today: a claim commits
  with its effect. The rule covers a writer that breaks this, and a repeat is
  then answered `idempotency.in_progress`, not applied.
- Waking the session that wrote the work, a context across tasks at the start
  of a session, and predicting which files or tests a change touches.
- Whether a token estimate from the text matches a given model's count.

## Measure in use

After one month, over the tasks taken with a context: mean tokens per
context, and the rate of a second send-back for each branch of rule 3 (author
session, new session with the notes, new session without). If a new session
with the notes is sent back again as often as one without, rule 3 is
dropped and the failed handoff is always left out.

## Alternatives rejected

- **A text for each surface.** Two composers drift, and the reader on one
  surface misses what the other shows.
- **Always giving the failed handoff, or giving it marked as unverified.** The
  bench lowered the new session without the notes, and the mark did not
  recover it.
- **Never giving it.** It costs the new session that has the notes what the
  bench shows it gains.
- **The note as it is now instead of as it was.** An edited note is not what
  the handoff was written on, and nothing would say so.
- **The state from memory.** See the context above.
- **Cutting the send-back to the budget.** The one piece whose absence sends
  the work back a second time.
- **Consuming the handoffs in a call of their own after the take.** A crash
  between the two repeats them or loses them.

## Amendment (2026-12-22, task 0fa73a5c): nothing is given past the budget

Rules 2, 3 and 7 gave three pieces whole past any budget: the send-back,
the step to do next and a checker's handoff. A checker's take then has no
bound at all. The second check of task 0fa73a5c measured one through the
MCP gateway: a handoff of the most each field admits and a send-back with
a long comment made `task_lease_acquire` answer 446,682 bytes, its context
362,962 tokens against a budget of 8,000. The read budget charges a
composed part and does not cut it again (docs/adr/0064), so nothing
downstream bounded it either.

**Decision.** No piece is given past the budget. A piece that does not fit
whole is cut, and each text it quotes that is not given whole is listed
among what was left out with a cursor that `read_text` reads on from
exactly where the cut left it: a task's description, a checker's comment,
a note of a check's report (an assertion's or an attack's, a new kind of
cursor addressed by the check and the note's place in it), and each field
of a handoff, quoted one by one under its own name so each has its own
cursor. The send-back still comes first and takes at most half the
budget, so the handoff a checker checks, which comes after it, keeps
room. The contract, the notes a handoff was written on, a predecessor's
message and a memory have no cursor of their own: cut, they are listed
with the call that returns them whole, as before. A failed round's handoff
and its notes still go together or not at all (rule 3).

The list of what was left out is held to the same budget as the text, in
the same unit. The third check of the task measured a take whose text kept
within its 8,000 tokens while the list beside it took 15,641 bytes for 57
cursors, each written twice (as a call and as a cursor) and repeated in the
text: the answer was 39,005 bytes. Now each line of the list is one way to
the rest, a call or a cursor, never both; the text says how many lines the
list beside it has rather than repeat them; and the budget charges the
list as the longer of its two forms, as the answer's `omitted` and as lines
written into one text (`TaskContext.one_text`, which the start of a session
and the CLI print). A cut makes room for the lines it adds before it is
made, and is made smaller when they do not fit.

The list takes at most half the budget, so the text keeps the rest (a
send-back of 50 attacks and 60 comments, all cut, gave the list 17,938 of
20,505 bytes when only the budget held it), and it holds to that half by
construction rather than by the rows it happens to have. The fourth check
measured why it must: 300 incoming handoffs whose notes the credential could
not read were 300 lines, each its own `get_note` call, and the list was given
whatever it cost (a take of 33,214 bytes, 16,892 tokens of 8,000). Two
things close it:

- A reason that applies to a whole section is one line however many things
  it covers: the notes of incoming handoffs a credential without
  `notes:read` may not read are one line counting them, with
  `task_handoffs_list`. A line decided before the budget is its own call,
  so nothing of its kind stands for it.
- When the lines are more than the list's half, it is shortened a step at a
  time until it fits: the section with most lines keeps its first ones and
  one line per kind stands for the rest, the call that lists them from the
  first not named (`list_comments` from a keyset cursor, `task_checks`,
  `task_handoffs_list`); then every section one line per kind; then one
  line per section, the call that has all of it, counting what it stands
  for; then one line for everything, the call of the first section in the
  order they are served, counting every line. When that section is a person's
  decision not to do the task, which holds nothing of the work, the call of
  the next one follows it. That last line is a section
  name, a reason, a count and a call of fixed form (a title in it is cut to
  40 characters), so its cost does not follow the rows. Which step the list
  takes is decided by its half alone, never by how much text was given (a
  text that took the list's room cut after cut shortened 100 lines of a
  kind each down to the one line for all at 8,000); the text never takes
  the one line's room while anything is left out; and a budget is at least
  500 tokens (`task_context.MIN_BUDGET_TOKENS`, the setting's floor and the
  least part of a session's start), half of which that line fits in every
  locale with the opening sentence beside it. So the list fits whatever is
  left out, and the take fits its budget.

The take declares the size its context may take on the wire (its budget in
bytes and a fixed allowance for its other fields), and the read budget logs
a composed part past what it declares, which fails the test in which it
happened.

This reverses the rejection of "cutting the send-back to the budget". What
that rejection protected was the reader having the reason, and a cut that
says where the reason goes on, one call away, keeps it; a send-back given
whole without bound broke the take for everyone who read it.

**What it does not cover.** The budget is an estimate in tokens from the
text (2.87 bytes a token, every character outside ASCII counted escaped,
so never less than the wire's bytes); the declared size is checked where an
answer is rendered, not proved. A comment whose line stands for it is
reached through a page of `list_comments`, not a cursor into its own text:
from there `read_text` goes on as from any comment.
When all that the first section left out is the end of one text, the one line
for everything carries that text's cursor in place of the section's call. At
500 tokens a checker's context lost the cursor of the handoff it is there to
read on a task with a checklist item or an answered step: four sections named
cost 294 tokens against a half of 250, so the list was its one line. It is
still lost when a section served before the handoff left something out, a
send-back or a step with no outcome: the line then names that section's call.
The one line for everything names the call of one section: the others are
named only by a budget that holds one line a section. At the default budget
the list never gets there (one line a section at its longest is measured by
`test_task_context_list_bound` well under half of 8,000), so it is the start
of a session, whose parts may be 500 tokens, that can meet it, and the take
of the task lists the rest.

**The call of a line has what the line leaves out** (corrected 2026-12-23,
found by the fifth check). A checklist cut from the state named `get_task`,
which carries none; the steps with no outcome were named by an empty call; an
incoming message named `get_note`, which has the note handed over and not the
message; and the notes a handoff was written on named `get_note`, which has
them as they are now and never the memories. A line names every read its piece
is made of: the state is `get_task`, with `list_checklist` and `task_steps` when it has items and
steps; the
steps are `task_steps`, a read added for it (the calls made with a step key in
the round, paged, each with whether its outcome is on record); an incoming
handoff is `task_handoffs_list`, and `get_note` when its note was quoted (one
line for many of them says `get_note` of each `artifact_note_id` the list
gives, since the list has the ids and not the texts); and
what a handoff rests on is the revision of its note (`get_note_revision`) and
its memories, whose ids `task_handoff_get` now answers. Each of those calls is
held to the read budget and read on to its end (docs/adr/0064, amendment of
2026-12-23), and the test that makes them, one for each section, is in
`core/tests/test_read_budget_inventory.py`.
