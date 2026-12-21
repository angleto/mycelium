# ADR-0089: An agent granted `time:log` adds the person's time, and the entry says who wrote it

Status: Accepted (2026-12-03; Angelo asked for it after an agent was refused
logging the time of a recorded call, task 2db6dca2, project mycelium)
Relates to: ADR-0083 (an agent's time runs beside the person's; this record
amends its section 1 on manual entries), ADR-0072 (the caller classes),
ADR-0028 (identities: who an assistant is in a workspace).

This record decides that a model may add a finished entry to the person's
own time when the person granted its assistant the `time:log` permission.
The entry is the person's, billed as theirs, and records who wrote it. Pausing,
resuming, correcting and deleting entries stay the person's.

## Context

ADR-0083 section 1 made every manual entry a person's act, an agent's own
included, on the argument that "a model writing past intervals into a
person's billable time is the one kind of entry nobody can check afterwards".

The case that reopened it: a phone call recorded on a voice recorder,
archived by an agent that read its start and its length off the recording,
and the person asking that agent to log the call's time on a client's
project. The interval was not the agent's guess: it was measured by a device
and the recording is linked from the entry's work note. The agent was
refused, and the person had to type in, by hand, a figure the agent already
had exactly.

Two things in the original argument do not hold for this case. The entry is
checkable afterwards, because the source of the interval is archived beside
it. And the person's control over their billable time does not need the
refusal: it needs to be able to tell such an entry apart from their own, and
to correct or delete it, which they always could. Approval in advance (an
entry that waits for the person) was considered and rejected by Angelo: the
time is recorded, and it is the person who may mark it non-billable or
delete it.

## Decision

### 1. A separate permission, `time:log`

`POST /time/entries` and the MCP `add_time_entry` require `time:log`, no
longer `time:write`. It is catalogued `danger`, because it adds billable
hours to a client, and it is not self-service: an owner grants it to an
assistant in Settings, like the other danger keys.

`time:write` keeps what it did: start and stop the agent's own timer.
Timing its own work and writing past intervals into the person's time are
different powers, and an assistant should be able to hold the first without
the second. Nothing is lost by moving the route: until this record every
agent was refused it anyway.

A token bound to no assistant (the CLI's, a legacy one) holds every key but
those reserved to a person, as it already does for every other danger key.
Making `time:log` the one exception would be a special case without a
reason; narrowing bare tokens is a separate question for all keys at once.

### 2. The entry is the person's, and names its writer

A model's manual entry has the person as `user_id` and no worker: it is the
person's time, counted in their totals, billed at the person's rate, and not
an agent's elapsed time (ADR-0083 section 4 does not apply to it).

Two columns record who wrote it, migration 0046:

- `entered_by_kind`: the credential kind of the model (`mcp_token`,
  `human_telegram`, ...). NULL for the person's own entry.
- `entered_by`: the assistant's identity, when the credential is bound to
  one. `ON DELETE SET NULL`, so deleting an assistant never deletes billed
  time, and the kind still says a model wrote it.

The API and MCP return them as `entered_by_kind` and `entered_by_handle`,
and the time page shows "written by @handle" (or "written by AI" when there
is no assistant) on every such entry. A correction by the person keeps them:
they say who wrote the entry, not who last touched it, which the audit log
already records.

The server itself (a `system` caller) is refused: it has no reason to write
past time, and an entry nobody chose is the one that really could not be
checked.

### 3. What stays the person's

Correcting an entry's interval or task, and deleting an entry, whoever
wrote it. ADR-0083 section 1 is otherwise unchanged.

Pausing and resuming were listed here too (a paused entry keeps only its
active total, so its interval could not be told apart from a gap). That
part is superseded on 2026-12-12 by the amendment of ADR-0083 section 1,
Angelo's decision on task 6568cd4d: a model pauses and resumes the timer
of the worker it works as, never the person's; its pause closes the entry
and its resume opens a new one, so no agent entry carries a pause.

## Alternatives rejected

- **An entry that waits for the person's approval** (the proposals
  framework, ADR-0075). Rejected by Angelo: the time is to be recorded, and
  correcting or deleting it afterwards is the person's control.
- **Keeping the route on `time:write`.** Every assistant that may time its
  own work would also write into the person's billable time, with no way to
  grant one without the other.
- **Recording the writer only in the audit log.** The log answers "who did
  this" for someone who goes looking; the person reading their time does not,
  and the entry must say it where it is read.

## What this does not cover

- Whether the interval an agent writes is right. The permission says the
  person trusts this assistant to write their time; the entry's note says
  where the figure came from. Nothing here verifies a recording against it.
- Overlap with the person's own entries. A manual entry by the person was
  never checked against overlap either, and the two are the same kind of row.
- Reports filtering by writer. The fields are on every entry; a filter is
  added when someone needs one.
