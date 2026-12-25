# ADR-0063: Possession of a task is an object, not a column

Status: Accepted (2026-09-16); amended 2026-12-15 (task 648296e7: the lease lives with its
worker, and a worker that lost it writes nothing on the task)
Relates to: ADR-0049 (working memory delegated to the caller — this is the
"shareable working-set object" it left open), ADR-0025 (work orchestration:
the contract-net `offer`/`claim` this does not replace), ADR-0036 (the agent
event bus, which this deliberately does not emit onto — see Consequences),
ADR-0002 (optimistic concurrency, which remains the arbiter of field writes).

## Context

A workspace here runs fifteen agent sessions at once: ten take work from the
first station, do it and move it on; five take work from the checking station
and either close it or send it back. Three failures came out of that, and they
are one absence seen from three angles.

**Two sessions take the same task.** `set_state` takes an `expected_version`
and `claim_task` was made atomic, so nothing is lost in the database: the
second writer gets a conflict. What is lost is the work it had already done
before the conflict, and no version gate gives that back. The read and the
write are two round trips; the ranking that produced the read is deterministic;
fifteen callers asking a deterministic ranking the same question get the same
answer. `what_can_i_do_now` says of itself that it is scoped to the caller's
own tasks, and in this workspace every session resolves to one identity
(`whoami`, live: one `identity_id`, and every open task carrying it as
assignee), so "the caller's own tasks" is the same list fifteen times. The
collision is the designed behaviour of two correct pieces composed, not a bug
in either.

**A session moves a task to the checking station and keeps working on it.**
Reported as a discipline problem. It is not: the session had nothing to hand
back. It moved a column. Possession never existed, so surrendering it could not
be a step, and the workflow's own description of that station — which does say
the check is done by somebody other than whoever did the work — had nothing
behind it.

**A session dies and its task is held forever.** Nothing expires and no sweep
looks. Of the three this is the only plain missing backstop.

`in_progress` had been doing a lock's job without being one: anyone may write
it, it names no holder, it does not expire, and it cannot be released because
it was never taken.

There are three leases in this codebase already — webhook delivery, payment
connectors, the SdI two-phase dispatch — and all three are on actors with an
external effect that must survive a mid-flight crash. There was none where
fifteen concurrent actors run.

## Decision

**Possession is a first-class durable row with a holder, a deadline and a
release reason, separate from the task's state.** `task_leases`, migration
0017, with `task_lease_acquire` / `task_pull` / `task_lease_renew` /
`task_lease_release` / `task_leases_list` on MCP and their REST siblings.

The exclusion lives in two places, neither of which is a check in application
code:

- `uq_task_leases_live`, a partial unique index on `task_id WHERE released_at
  IS NULL`: at most one live possession per task, decided by the datastore.
  Expiry is not in the predicate, because an index cannot read the clock; the
  service compares the deadline and a worker sweep reclaims.
- `SELECT ... FOR UPDATE OF tasks` on the task row, taken by both entry points
  before either touches the lease table, so acquiring by id and pulling from a
  queue serialise against each other on one lock. Acquiring by id waits for
  the lock; pulling takes it with `SKIP LOCKED` and passes over a task it
  cannot lock at once (corrected 2026-12-12: this said both took it with
  `SKIP LOCKED`).

**A lease is held for the duration of one workflow state.** Moving the task to
a different state releases it in the same transaction — `handoff` to a
non-terminal state, `done` to a terminal one. That is what makes "moved it on
and carried on working" a refused write rather than a habit to discourage: the
mover holds nothing afterwards and its next write to the task says so. The rule
names no state, because the workflow is configuration a project can override.

**The holder is a working session the server mints: `agent_workers`, and
`task_leases.holder_worker_id` is a nullable FK to it.**

Nothing in a request distinguishes fifteen sessions from one, and that is by
design twice over. One authorization on a machine yields one credential that
every session launched there reuses, which is the point of the connector flow
and is not going to change. And the MCP transport is stateless deliberately
(`mcp/server_http.py`): in stateful mode the principal froze into the session
task and `Mcp-Session-Id` became ambient authority that could be replayed, so
the session id was removed rather than kept.

So the holder cannot be the credential, and it must not be a name the client
invents either — two sessions would collide by accident, the server would
believe one worker held both leases, and a renewal from either would extend the
other's possession. The server mints the id: a session asks once, gets an
opaque id, passes it thereafter. Automatic, nothing created in advance, no
second authorization, and it cannot collide because the caller does not choose
it.

Nullable, because a caller that never opened a worker — the UI, the CLI, the
scheduler — is held by its user. Making it mandatory would oblige every one of
those to open a worker, which is writing a contract for clients that do not
exist.

**`pull` is one round trip.** Choosing and taking are one statement under one
lock, ordered exactly as `list_tasks` orders by default so the head of the
queue is the head of the list the agent was shown.

## Alternatives rejected

**Leave it to optimistic concurrency, which is what the previous design
decided.** That refusal is correct and does not reach this object, by the
criterion it states itself: leases belong to actors whose external effect must
survive a mid-flight crash, and the object it weighed was a write to a note
part, which has none — a stale writer takes a conflict, a crashed one leaves
nothing to recover. An agent *executing* a task edits a working tree, runs a
gate and writes commits; the effect outlives the crash and the task row is the
only record that the work was in flight. Applied to this object the same
criterion selects for the lease. Three things that refusal rejected stay
rejected and are respected here: no host column on `agent_tokens`, no presence
table, and optimistic concurrency remains the arbiter of field writes.
*Amended 2026-12-13 by [ADR-0121](0121-a-run-executes-in-a-client-of-the-hub.md)
(P1): possession also binds a model's writes on a task, not only its moves. A
worker that does not hold the live lease does not write on the task while
another worker holds it; optimistic concurrency remains the arbiter between
the writers possession admits.*

**Extend `offered` + `claim_task`.** It is atomic, and it is not a queue: it
needs an owner to offer each task first, it awards to a `user_id` that is
shared, it does not move the state, and it never expires. Four properties
missing, and adding all four to it is this table with a worse name. It stays as
what it is, the human contract-net announcement.

**One credential per agent session.** Proposed first and wrong, and wrong in a
way worth recording because it looked reasonable. It means minting fifteen
`ai_assistants` by hand, distributing fifteen secrets, and an authorization per
agent — against a connector flow whose whole value is one authorization for the
machine. It is also a step backwards from what this codebase already built: the
device grant (`routers/device.py`) exists precisely so a client is approved
from a session "instead of being handed a secret by a web page". A credential
identifies a client installation, not a session, however automatically it is
obtained, so even done perfectly it answers a different question.

**A caller-declared worker string.** The first thing built, and it works right
up until two sessions pick the same string. Nothing notices: the server reads
them as one holder, and a renewal from either extends the other's possession.
Free and automatic, and the failure is silent, which is the combination this
register treats as worse than an expensive mechanism.

**A column on `tasks` (`held_by`, `held_until`).** Cheaper and loses the
history, which is the part that answers the question the checking station asks:
who handed this over. It also makes the row two things at once again, which is
the defect being repaired.

**Have the sweep move reclaimed tasks back a state.** Where a task should
return to is a workflow question with a workflow answer, and a sweep guessing
would write a transition nobody chose, on a workflow a project can override. It
would also destroy the evidence: the state the task was in is what says how far
the dead session got. The sweep releases possession and leaves the task where
it is — visible, pullable, honest.

## Consequences

- **A possession nobody can see is worse than no possession, so it is said before
  it is enforced.** The task screen loads the live lease with the task and names
  the holder and the deadline above the state control; the refusal carries the
  same two facts in the error's `params`, resolved server-side, because a
  refused write is exactly the moment a caller has no second round trip to spend
  finding out who blocked it — and that is as true of an agent as of a person.
  The holder's NAME travels, not its id: neither a person nor an agent can
  resolve a uuid. The first version of this shipped without any of it, and the
  screen reported a possession conflict with the generic stale-version sentence,
  which tells somebody to reload — round a loop that cannot terminate, because
  reloading changes nothing about who holds it.
- **Freeing a task is not the same operation as taking it**, and the interface
  needed the first while the service only had the second. `preempt` releases the
  lease and leaves the task available; acquiring with `preempt=True` assigns it
  to the caller. A browser tab must never do the second: it holds nothing
  reliably, closing without releasing, so it would trade one stuck task for
  another.
  Taking back is an owner's act, and the page acts as a member until its person
  raises the role: an owner who acts as a member asks for the owner's role in
  that one request, and the button says so (2026-12-25, task 32f751d7). Refused
  before it, an owner was told so at the foot of the page and the lease ended
  only with its session. The server clamps the role to the membership
  (docs/adr/0100), so nobody else gains the act.
- **Recovery needs nobody, on both paths, and they differ only in speed.** A
  session that is shut down calls `worker_close`, which gives back every task
  it holds in the same call: free immediately, because that is the one case
  where the system knows the work has stopped. A session that is killed calls
  nothing, and its tasks are freed when the leases expire and the worker sweep
  reclaims them. No person is on either path. What the sweep does NOT do is
  move the task back a state, so a reclaimed task sits where the dead session
  left it, which is the truth about how far it got.
- **The same holds for the worker, and for two months it did not.** The sweep
  freed a dead session's tasks and left its worker open, because only
  `worker_close` ever closed one. On 2026-11-17 production had 157 open workers
  out of 167 opened, one of them holding a task, and the sessions panel counted
  all 157 as working. The sweep now also closes a worker that holds no
  unreleased lease and has not been seen for `agent_worker_idle_close_seconds`
  (six hours by default, several lease TTLs). It releases nothing: a worker
  with an expired lease waits for the reclaim to run first. The race with a
  session taking work at that moment is closed in the database, not by
  reading first: every call that names a worker holds its row `FOR SHARE`,
  matching only an open worker, until the call ends. A close that commits
  first makes the call re-read the row and back off; a call that holds the
  row first is skipped by the idle close, and waited for by an explicit one.
  `last_seen_at` is stamped after the call has committed, in a short
  transaction on the call's own connection that never waits on a row, so
  calls of one worker do not wait on each other and no call asks for a
  second connection (task 06283377: as an UPDATE in the call's transaction,
  the stamp held a streamed upload's worker for the whole upload; on a
  connection of its own, it waited on a saturated pool). A session that was only
  quiet is refused once with `worker.not_found`, opens a new worker and
  carries on; it held nothing. `last_seen_at` is therefore no longer only a
  reading: it decides when a worker ends, though still never when a lease
  does.
- **The deadline is the only thing that frees a crashed holder, so the default
  is a real decision and it is not measured.** 3600s means a killed session can
  hold a task for up to an hour. Shorter recovers faster and starts stealing
  work from sessions that are alive but quiet, which is the collision this whole
  mechanism exists to prevent; the cure would be for long work to renew, which
  is discipline again. It stays long until somebody counts how long a task
  actually takes here.
- A task nobody holds is movable by anyone. Possession constrains only what it
  covers, which keeps the UI, the CLI, the scheduler and any agent that never
  took a lease working unchanged. The owner may always move a task: somebody
  has to be able to unstick a workspace without waiting out a deadline.
- The default TTL (3600s) is a guess and is documented as one. Nobody has
  measured how long a task takes here. It is the first number to revisit once
  the sweep has a week of `release_reason='expired'` to count.
- **The checking-station rule is on by default, and its precondition is not
  the one it first appears to be.** `exclude_own_handoffs` refuses a task the
  caller handed off itself. It keys on the WORKER id, not on identity, so two
  sessions sharing one assistant already satisfy it as long as each names
  itself; what breaks it is callers that omit `worker_id` and fall back to the
  credential, because then every checker is formally the author and every check
  is refused. Provisioning one credential per agent closes that case too, by
  making the fallback itself distinct, and that provisioning is what this
  default is downstream of. It remains a parameter because re-checking your own
  work deliberately is legitimate, and that is the caller's decision rather
  than a state of the world.
- **Nothing is emitted onto the ADR-0036 bus, and that is a deferral with a
  measured reason rather than an oversight.** The bus read half is wired and
  granted (`list_events`, whose own docstring says it is how an agent observes
  its collaborators) and nothing writes task events to it. It was tempting to
  fix that here. Two measurements stopped it: the `kind` vocabulary is a
  five-value DB CHECK about the note graph (`read`/`propose`/`commit`/
  `reject`/`snapshot`), so a lease event has to be squeezed into a word that
  means something else; and `propose`/`commit` count against the per-actor
  anti-runaway quota, so emitting on every acquire would spend an agent's
  runaway budget on taking work. Both are decisions about the bus's own
  vocabulary and belong to the bus. Meanwhile the coordination question is
  answered: `task_leases_list(include_released=True)` says who holds what and
  who handed what off, and every acquire and release is in the activity log.
  A release somebody made carries that actor and the token; a release
  nobody made -- a deadline that passed, ended by the sweep or by the next
  holder finding it -- carries no actor, and names the worker that stopped
  answering and the deadline it missed. A lease taken over by the owner
  gets its own release row, `preempted`, beside the owner's `acquire`.
  Each release is logged once: a lease is ended in one place, by an UPDATE
  that takes only a row still unreleased, and only the path whose UPDATE took
  it writes the row, so two paths racing on one lease (the sweep and the next
  holder, a closing worker, or the holder giving it back) cannot log it twice
  or overwrite the reason the first one recorded. The two paths that end a
  lease because its deadline passed put the deadline in that UPDATE too, so a
  renewal that commits first keeps the lease; and a renewal is itself an
  UPDATE that takes only a row still unreleased, so it never extends a lease
  the sweep has ended. A caller told "extended" holds the task, and a caller
  whose lease was ended is told it does not.
- The lease is advisory about files. Mycelium is not a filesystem mutex: it
  says who holds the work, not who holds the file. Two agents editing the same
  tree is a client-side problem with a client-side answer (per-agent working
  trees), and nothing here should be read as covering it.

## Amendment (2026-12-15, task 648296e7): a lease lives as long as its worker, and a worker that lost one writes nothing on the task

Scope decided by Angelo on 15 December 2026 (revision 3 of the task); the two
points it left open were decided on the task the same day, by the attack
recorded there. Migration 0098; theory/Lease.sym, claim 2b. It carries out
the first primitive of ADR-0121.

**Context.** A lease lasted the hour it was granted whatever its worker did:
a call to the hub stamped the worker as seen, and only an explicit renewal
moved the deadline. Measured on 15 December over 200 leases taken since 12
December: 25 ended by expiry, and the worker of 21 of them was still alive;
in 9 the worker came back 3 to 20 minutes after the deadline, having worked
without calling the hub. And the deadline bound nothing: only a move checked
possession, so a worker that had lost the task went on commenting on it and
editing it while another held it.

**Decision.**

1. *A lease lives as long as its worker.* Every call that names the worker,
   and every report of the host session the worker joined, pushes the
   deadline of the leases it holds to the TTL that was granted, counted from
   now (`task_leases_keep_alive`), once that gains a minute: a write of the
   lease per call would buy seconds. A lease already past its deadline is
   not brought back. The push is a renewal the holder did not
   have to ask for: never past what the task's budget in seconds leaves
   (the grant records the other possessions' spend), never on a task waiting
   for a person. The deadline stays, as the detection of a worker that died.
2. *A worker that lost a task writes nothing on it until it takes it again.*
   Lost is a last lease on the task ended `expired` or `preempted`. Every
   write that names the task as its context is judged in the database,
   whatever door it came through: the task, its tags, checklist,
   collaborators and dependencies, its comments, the links from notes, a
   memory written with the task as its source. The refusal is
   `task.lease.fence_stale` (409) naming who holds the task now, and it
   closes the executor's run, which does not retry it (ADR-0121). The task's
   row is locked before the lease is read, so a take in flight is seen.
3. *A presented fence is compared.* A write may present the fence of the
   possession it was made under (`X-Mycelium-Lease-Fence` on REST); it is
   refused unless the worker holds the live lease with that fence, which
   catches a write from an earlier possession arriving in a later one of the
   same worker.

**Consequences.** A session that is alive keeps what it holds while it lives,
including a task it no longer works on. That is shown, not undone: each
write the holder makes on the task stamps the lease (`touched_at`), and a
lease whose holder has not written on its task for longer than
`task_lease_idle_seconds` (the TTL by default, so the sign appears when the
lease would have lapsed before) is listed with `idle_since` on REST and MCP,
marked on the board and the task page, and flagged by the CLI. Taking it
back stays the person's act. A person, a model with no worker, a worker that
never held the task and one that gave it back itself are not judged. MCP
carries no fence: the argument would be published on every write tool, the
cost measured for `worker_id` in the registry's input schemas, for a case
(a retried call spanning two possessions of one worker) that an agent on MCP
does not produce; it is the gap REST closes and MCP does not.

**Alternatives rejected.** A heartbeat per task, as durable engines ask of an
activity: an agent writing code for an hour does not beat, which is the
defect measured. Every call alone, without the session: it saves 14 of the
25 leases and not the long work without calls. Liveness derived at read
time (a lease is held while its worker was seen within its TTL): every
reader of the deadline (the sweep, a reclaim, a pull, the close and move
guards) would have to apply it, where the push keeps one writer. Refusing
writes on every object linked to the task, notes included: a note is shared
and may be linked to several tasks, and holding it would stop legitimate
work on something that is not the task's.
