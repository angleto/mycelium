# ADR-0083: An agent's time runs beside the person's, and is billed as elapsed

Status: Accepted (2026-11-27; Angelo asked for it, answered the four
questions of the analysis in note cb5d9e96, project mycelium, and approved it)
Relates to: ADR-0063 (possession: the worker an agent works as), ADR-0078
(the session above the worker, and how it closes), ADR-0072 (the caller
classes), ADR-0070 (report windows count an entry by its start), ADR-0025
(a person is serial, an LLM agent is a parallel resource).

This record decides how an agent's time is tracked and billed. An agent's
timer never touches the person's, and records which agent ran it. It ends
with the agent's last sign of life. Reports bill agents by default as the
union of their intervals per client, added to the person's own time, at an
agent rate that defaults to the person's.

## Context

Angelo, 2026-11-27: agents tracking time must not interrupt his. They should
track in parallel by default. Billing their work should be possible as
elapsed time (one hour with two agents in parallel bills one hour) or as a
sum (two hours). Elapsed is the default.

Measured on 2.4 at f30f20f4:

| what | measured |
|---|---|
| an agent starts a timer over MCP with default arguments while the person's runs | the person's entry is stopped; probe test against Postgres, run twice |
| why | an agent token's subject is its owner (`security.py`), so `start_timer` writes the person's `user_id`; `parallel` defaults to false on MCP, REST, CLI and service, and the serial timer is found by `user_id` alone |
| who did the work, on an entry | nothing: no worker, session, run or token column; `executor_kind` is copied from the task, not the caller |
| how reports aggregate | a sum of `duration_seconds`, rounded per entry; no union of intervals anywhere |
| where the rate lives | only on the client (`ClientProfile.hourly_rate`, via `entry_terms.rate_of`), snapshotted on the entry |
| invoices | read no time entries today |
| a forgotten timer | nothing closes it; today the next serial start does, by accident |
| `start_timer` over MCP | takes no `worker_id`, unlike the tools that move tasks |
| a worker with no lease, silent | closed by the sweep after 6 h (`agent_worker_idle_close_seconds`) |
| a session whose process died | closed as `gone` by the machine's next reconcile, within about a minute (ADR-0078) |
| what refreshes a session's `last_seen_at` | a report, sent when its attention changes (a turn starts, ends or blocks), and the machine's reconcile; not each tool call, which sends nothing when the session is already working |

## Decision

### 1. The server decides who runs serial, from the caller class

`start_timer` reads `caller.current`. A person, the only serial caller,
keeps today's behaviour, and the `parallel` flag stays for a person who
wants a parallel timer of their own. Every other caller (agent, mediated,
system) starts a parallel timer whatever `parallel` says, and only as a
worker (section 2): mediated and system callers have none, so they start no
timer. Such a caller stops only its own worker's timer. Pausing, resuming,
manual entries, corrections and deletions are the person's, an agent's own
entries included: a model writing past intervals into a person's billable
time is the one kind of entry nobody can check afterwards.

Amended by ADR-0089 (2026-12-03): manual entries are no longer the person's
alone. An assistant granted `time:log` adds a finished entry to the person's
time, and the entry records who wrote it.

Amended on 2026-12-12 by Angelo's decision (task 6568cd4d), superseding the
pause and resume of ADR-0089 section 3: pausing and resuming are no longer
the person's alone. A model pauses and resumes the timer of the worker it
works as, never the person's, the way section 2 says an agent does it.
Corrections and deletions stay the person's.

The person's own controls see only the person's own timers. `stop_timer`
with a task, the serial timer, `GET /time/running` and
`list_running_timers` ignore every entry with a worker, so an agent timing
the task the person is timing is the ordinary case, not a conflict.

### 2. An agent's timer belongs to its worker

An agent starts a timer with the `worker_id` it works as (ADR-0063), like
every possession verb. A timer started by an agent without one is refused:
an agent entry nobody can end is the stale timer this record exists to
prevent. `time_entries` gains `worker_id` (nullable, null for a person's
entries). `user_id` stays the person: they are who the work is billed for,
and RLS and every report already key on it. "Agent time" means an entry with
a worker. `executor_kind` is no longer read to answer that question. A person's call
that names a worker is refused: their timer belongs to no worker.

A worker is one agent session and is serial within itself, as a person is:
starting a timer stops the worker's running one, and a partial unique index
keeps one running entry per worker. Agents run in parallel with each other
and with the person through their own workers.

Agents do not pause. A paused entry stores only its active total, not its
segments, so its interval cannot enter a union. An agent stops and starts
again instead. The `pause_timer` and `resume_timer` tools do exactly that
for an agent: pausing ends its worker's entry, and resuming starts a new one
from that entry's task, note, billability, memo and rate.

### 3. It ends with the agent's last sign of life

An open agent timer is closed when its worker closes, or when the worker's
session closes, whichever comes first. A close the agent asked for
(`stop_timer`, `worker_close`, a session ended by its person) ends the
entry at that moment. A close by a sweep (a worker idle for 6 hours, a
session `gone` or idle) ends it at the agent's last sign of life: the later
of the worker's and the session's `last_seen_at`. The session's is
refreshed when a turn starts, ends or blocks, and by the reconcile, so an
agent that dies mid-turn stops counting at the start of that turn: what is
lost is at most the turn it died in, never billed as work nobody saw. The
end is never before the entry's start: an agent with no sign of life after
starting its timer ends it where it started, a zero-length entry that says
it ran and counted nothing, and `ck_time_entries_interval` admits it.

### 4. Billing: elapsed by default, sum on request

A report bills, over its window (entries counted by their start, as
ADR-0070 says):

- the person's own entries, summed, as today;
- plus the agents' entries, by default as the **union** of their intervals
  per person and client: an hour in which at least one of a person's agents
  worked for that client counts once. With `agent_mode=sum` they are summed
  instead. Two people's agents never share a union: billing is each
  person's, and a union across them would bill one of them nothing.

Every report is grouped on some axis (client, project, task, user, a day),
and most axes cut a client in parts. A union taken inside each bucket would
make the totals depend on the axis: two agents on two projects of one
client in the same hour would be one hour by client and two by project. So
the union is computed per person and client, and each agent entry carries
its **share** of it: at each instant covered by k of those entries, each
gets 1/k of it. An entry's share is its duration scaled by that fraction of
its interval, so a lone entry's share is its duration and the shares of a
person and client add up to their union. Every axis and every day is then a
sum of per-entry shares, and the reports keep agreeing with each other. In
sum mode the share is the duration.

Shares are computed among the entries of the report being read, those that
started in its window, and separately for billable and non-billable
entries, so a non-billable entry never shrinks a billable one's share. The
same entry can show a different share under a window that cuts its
neighbours differently; that follows from counting entries by their start.

`ClientProfile` gains `agent_hourly_rate`, nullable. An agent entry
snapshots it at its start, or the client's `hourly_rate` when it is null
(Angelo, 2026-11-27); the live backfill of a missing snapshot follows the
same rule. Each share is billed at its own entry's snapshot, so where
overlapping entries carry different rates (the rate changed while both
ran) each piece of the union is billed at the mean of the rates covering
it. A share is a whole number of seconds: the exact fractions of a person
and client are apportioned by largest remainder, so their shares add up to
the rounded union, and each share is then billed like any entry. Rounding
fractions per bucket instead would break what the daily report promises,
that its days add up exactly to the report beside it.

The figure is computed when the report is read, never stored. No invoice
reads time today. The invoice that first does will freeze the mode and the
figures on its lines (ADR-0009). `agent_mode` reaches every time report,
its CSVs, the MCP report tools, `mycelium timer report` and the web Time
page; the per-task table follows it too, so it never contradicts the charts
above it.

## Phases

- **A.** Section 1, the caller-class rule; `worker_id` on `time_entries` and
  on the timer tools; section 3, closing with the worker and the session.
  Tests against Postgres: an agent's start leaves the person's timer
  running (recorded failing on 2.4 first); an agent cannot stop, pause or
  edit the person's entry; a dead session's timer ends at its last tool
  call, not at the sweep. Until B the reports still sum an agent's entries
  into the person's time, as on 2.4. Rolling A back ends the agents' running
  timers at that moment, since without `worker_id` they would be the
  person's, and keeps their zero-length entries under the older check,
  restored `NOT VALID`.
- **B.** `agent_hourly_rate`, the shares of the union and `agent_mode` in
  the reports, the CLI and the web report. Tests: one hour with two agents
  gives one hour elapsed and two summed; a person's hour plus an agents'
  hour gives two; a rate change mid-overlap splits; two projects of one
  client give the same total by client and by project; two people's agents
  do not share a union. The analysis behind section 4 is note c4b4f4c5,
  project mycelium.

## Alternatives rejected

- **Parallel as the flag's default.** It is what fails today: the default is
  chosen by whoever calls, and a model's default call stops the person's
  timer.
- **Agent entries under a user of their own.** Billing is the person's, and
  every report and RLS policy keys on the person; a second user would split
  one client's work in two places.
- **One union over the person and the agents.** Measured against the
  request: a person's hour and two agents in the same hour would bill one
  hour, so the agents would cost nothing (Angelo chose the sum of the two,
  2026-11-27).
- **A union per task or per project.** Two agents on two tasks of one client
  in the same hour would bill two hours, which is the sum mode under another
  name. The client is where the rate and the invoice live.
- **Closing an agent's timer on the worker alone.** A worker with no lease
  is closed after six silent hours, and an agent can work that long without
  calling Mycelium; the session's turns are the better sign of life.

## What this does not cover

- **What an agent's hour is worth** beyond the rate: factors per agent or
  model are a rate on the client, or a later record.
- **Agents that never open a worker.** They cannot start a timer; their
  work is metered in credits (ADR-0019), which is not billing.
- **Time entries already written** by agents under the person's name. They
  carry no worker and stay the person's time.
