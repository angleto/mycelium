# The executor contract

What an executor (a client of the hub that works a task under a lease,
ADR-0121) must do and may rely on. This revision states one clause, derived
idempotency (P3); the other clauses are listed under "Gaps" with the task
that writes each.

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
| `step id` | The executor's name for the step, 1 to 64 of `A-Z a-z 0-9 . _ -`, stable across a resume of the same run. |
| `index` | The call's position among the writes of the step, from 0, in the order the step makes them. |

Two engines that run the same step of the same task in the same round derive
the same key: everything in it is either the hub's (task, round) or the run's
own checkpointed position (step, index). The key carries no worker, no lease
and no time, because a resume happens in a new process, under a new worker
and a new lease.

### Where it goes

On MCP, the `idempotency_key` argument, which every write tool takes. A key
starting with `task:` that does not match the form above is refused
(`idempotency.step_key_invalid`), never taken for a free-form key. A
free-form key is accepted only by the creates that declare it
(`create_task`, `create_note`, `add_comment`, `memory_write`) and refused by
every other write (`idempotency.key_not_step`).

### What the hub owes

In this order, in the transaction of the write:

1. Possession. The worker must be allowed to write on the task (the rule of
   P1): a worker that lost the task is refused, `task.lease.fence_stale`,
   for a first call and for a repeat alike. A repeat is never answered from
   the store to a worker that no longer holds the task.
2. The round. A key naming a round other than the task's current one is
   refused, `idempotency.round_closed` (422), with both rounds in the
   parameters.
3. The claim. The first call is applied and its answer kept with the key,
   in the same transaction: the effect and the key commit or vanish
   together, and a refused write keeps no key. A repeat with the same
   request returns the first answer and applies nothing. The same key with
   another request, on the same tool or another, is refused,
   `idempotency.body_mismatch` (422: stop, the executor has a defect). A
   first call still in flight is `idempotency.in_progress` (409: retry
   later).

### How long a key lives

Until the task's round of verification closes: when `check_round` advances,
the keys of the earlier rounds are deleted in the same transaction, and a
deleted key cannot be used again (point 2). A key also goes with its task.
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
| Derived idempotency (P3) on MCP | Delivered (task 3aa8edfe). |
| Derived idempotency (P3) on REST | Not delivered: REST writes take `X-Mycelium-Worker` but no step key. |
| Identity and credential (P4) | Not written (task 8ef65960). |
| Pull and lease on identity (P1, P6) | Not written here (tasks 648296e7, 0089eacf). |
| Model call and spend (P5, P2) | Not written (tasks 06811aa5, d900250c). |
| Handoff on drain, interrupt as confirmation, run state, malformed argument | Not written (task a4617d01). |
| Conformance suite against a reference executor | Not written (task a4617d01). |
