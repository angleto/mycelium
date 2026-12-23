# The executor contract

What an executor (a client of the hub that works a task under a lease,
ADR-0121) must do and may rely on. This revision states one clause, derived
idempotency (P3), on every surface an executor writes through (MCP, REST,
the CLI) and with its theorem; the other clauses are listed under "Gaps"
with the task that writes each.

## Derived idempotency (P3)

An executor that resumes a run after a kill repeats the calls of the step it
was in. It names every write of a step with a step key, and the hub applies
each key once.

### The key

```
task:<task id>:round:<round>:step:<step id>:call:<index>
```

| Part | What it is |
|---|---|
| `task id` | The task the step works on: its full id, or the eight-digit short id the MCP surface hands out. Both forms are one key. |
| `round` | The task's round of verification, `check_round` in `get_task`: how many times its work has left a checking station or been reopened. The hub keeps it; a writer cannot set it. |
| `step id` | The executor's name for the step, 1 to 64 of `A-Z a-z 0-9 . _ -`, stable across a resume of the same run and unique to that run within the round (below). |
| `index` | The call's position among the writes of the step, from 0, in the order the step makes them. |

Two engines that run the same step of the same task in the same round derive
the same key: everything in it is either the hub's (task, round) or the run's
own checkpointed position (step, index). The key carries no worker, no lease
and no time, because a resume happens in a new process, under a new worker
and a new lease.

A step id belongs to one run within a round. A resume repeats the run's own
step ids, which is what makes it apply nothing twice; a fresh run of the
same task in the same round (not a resume: another attempt, another
engine's plan) must not reuse the step ids of another run. A fresh run that
does gets the other run's claims: the same call is answered the other run's
answer, and another request under the key is refused,
`idempotency.body_mismatch` (422), by design, since the hub cannot tell a
second run from a resume that changed its mind. The executor tells a resume
from a fresh run by its own persisted run state: a run it can reload, with
its checkpointed step and index, is resumed under the same step ids; with no
such state the run is fresh and names its steps anew (a run id in the step
id is enough).

### Where it goes

An executor reaches the hub over MCP or REST (ADR-0121), and a coding agent
on a person's machine may write through the CLI, which writes over REST.
The key travels on each:

| Surface | Where | Measured |
|---|---|---|
| MCP | the `idempotency_key` argument, which every write tool takes | `core/tests/test_step_keys.py` |
| REST | the `Idempotency-Key` header, on every write route | `api/tests/test_rest_step_keys.py` |
| CLI | `mycelium --step-key <key> <command>`, sent as that header with the command's write | `api/tests/test_rest_step_keys.py` |

A key starting with `task:` that does not match the form above is refused
(`idempotency.step_key_invalid`), never taken for a free-form key. A
free-form key is accepted only by the creates that declare it (on MCP
`create_task`, `create_note`, `add_comment`, `memory_write`; on REST the
routes that read `Idempotency-Key` for a client's create key) and refused by
every other write (`idempotency.key_not_step`). A step key where none can be
taken is refused, `idempotency.step_key_not_taken`: a read, a route outside
a workspace session (sign-in, the public invoice API, webhooks), and a
capability link, whose holder is not the session.

On REST a step key keys a body of any size, an attachment streamed to
`POST /attachments/stream` included, with or without a `Content-Length`. The
hub claims the key before the body arrives, on the path, the query and the
media type, and keeps a digest of the body read as the write reads it, in
the transaction of the write: a retried upload answers the first attachment
and stores nothing, and the same key with other bytes is another request
(`idempotency.body_mismatch`). A repeat is read to its end before it is
answered, since only its bytes tell it apart. A JSON body is compared by
its value, in the canonical form MCP's arguments are compared in, so a
resend with its keys in another order or its text spaced otherwise is the
same request. A multipart body is compared by its parts (name, file name,
type, content), not by its bytes, so a new boundary on the retry is the
same request. The answer a repeat receives is
the first one's status, body and headers, less `Content-Length` and
`Set-Cookie`.

The CLI sends the key with one write. A command that makes a second,
different write is refused before sending it, since a key names one call;
the same write resent after an unknown outcome is the same call. The key is
a per-invocation option, not an environment variable, so that it cannot
outlive the step it names.

The same key over two surfaces is two operations, so the second is another
request under the key (`idempotency.body_mismatch`), never a second effect.

The round is `check_round`, answered by MCP's `get_task` and by REST's
`GET /tasks/{id}`.

### What the hub owes

In this order, in the transaction of the write:

1. Possession. The worker must be allowed to write on the task (the rule of
   P1, migration 0098, as decided on task 648296e7): a worker that LOST its
   lease (it expired, it was preempted, or the write presents the fence of
   an ended possession) is refused, `task.lease.fence_stale`, for a first
   call and for a repeat alike, and a repeat is never answered from the
   store to it. A worker that GAVE the task back (moved it to another state,
   released its lease) is not judged by the lease: its repeat is answered
   from the store, even after another worker took the task. This is what lets a
   verifier whose verdict released its lease repeat that verdict and be
   answered (point 2). The acceptance clause "repeat after a change of
   possessor: `LEASE_FENCE_STALE`" means a lost lease. Measured in
   `api/tests/test_rest_step_keys.py`: a lost worker's repeat is refused
   (`test_a_repeat_by_a_worker_that_lost_the_task_is_refused_not_answered`),
   a verifier that gave the task back is answered after the author took it
   (`test_a_verifier_repeating_the_call_that_closes_its_round_is_answered`).
2. The round. A key is applied only in the task's current round. A key of
   the round that has just closed is answered if it was applied, never
   applied: the call that closes a round (a verdict out of the checking
   station, a reopen) is keyed in the round it closes, and a resumed run
   repeats it. Any other key is refused, `idempotency.round_closed` (422),
   with both rounds in the parameters.
3. The claim. The first call is applied and its answer kept with the key,
   in the same transaction: the effect and the key commit or vanish
   together, and a refused write keeps no key. A repeat with the same
   request returns the first answer and applies nothing. The same key with
   another request, on the same tool or another, is refused,
   `idempotency.body_mismatch` (422: stop, the executor has a defect).
   When a person has since erased what the call wrote, the kept answer goes
   with it and a repeat is refused, `idempotency.answer_erased` (404: the
   step was applied; go on without its answer).

Before all three, a repeat sent while the first call is still in flight (an
upload still streaming, say) is `idempotency.in_progress` (409: retry
later), answered at once: the hub does not hold the repeat open until the
first call ends.

### How long a key lives

Until the round after its own closes: when `check_round` advances from r
to r + 1, the keys of the rounds before r are deleted in the same
transaction, and the keys of r stay, answered and never applied (point 2),
until the next advance. A deleted key cannot be used again. A key also goes
with its task.
No time bound: a lease is renewed without a ceiling, so a step can be
repeated long after it ran.

### Effects outside the hub

The hub sees only its own writes. For an effect elsewhere (a push, a mail,
a third party's API) the guarantee is at-least-once: the executor passes
the step key to the tool, and the tool forwards it to the third party when
the third party accepts an idempotency key. Where it does not, a kill
between the effect and the next checkpoint repeats the effect.

## Gaps

| Clause | State |
|---|---|
| Identity and credential (P4) | Not written (task 8ef65960). |
| Pull and lease on identity (P1, P6) | Not written here (tasks 648296e7, 0089eacf). |
| Model call and spend (P5, P2) | Not written (tasks 06811aa5, d900250c). |
| Handoff on drain, interrupt as confirmation, run state, malformed argument | Not written (task a4617d01). |
| Conformance suite against a reference executor | Not written (task a4617d01). |
