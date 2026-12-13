# ADR-0115: Every write by a model names its worker

Status: Proposed (2026-12-09; task 06283377, project mycelium, branch
attribution-2.6). Extends [ADR-0063](0063-possession-is-not-state.md) (the
server-minted worker, and the argument that carries it) from possession to
every write. Relates to: [ADR-0072](0072-a-model-declares-work-done-only-as-the-checker.md)
(the credential predicate), [ADR-0078](0078-a-session-is-what-a-person-steers.md)
(the sessions row this feeds).

This record decides how a write is attributed to the working session that
made it: one transaction setting, validated once, stamped by the database on
every revision and activity row, and accepted on each surface in one place.
It also decides that a model does not write on a task without a worker: the
one its session opened when it has a credential of its own, the one the
server mints for the execution when the server hosts it (a dispatched run, a
Telegram turn).

## Context

Several agent sessions share one credential: a machine authorises once and
every session on it presents the same token. ADR-0063 gave each session a
worker the server mints, and the possession records carry it
(`task_moves`, `task_leases`, `task_verifications`, `task_escalations`,
`time_entries`). Nothing else did. `entity_revision` and `activity_log`
carried the credential (`actor_kind`, the token as `actor_subject_id`), so a
description edit, a comment, a task created or a `memory_write` could not be
attributed to the session that made it. The sessions row cannot show what a
session touched, a stalled session cannot be escalated with its work, and a
session cannot be woken on what it wrote.

Measured on integrate-2.6-b (324e11ad): of 349 tools in the MCP registry, 229
write by their declaration; nine took a `worker_id` of their own (the
possession and timer verbs, `set_task_state`, `escalate_task`, `worker_close`),
the other 220 had no way to name one. No REST route read a worker outside the bodies of
the possession and timer routes, and the capability tokens an agent mints for
a shell carried none.

## Decision

1. **The worker travels with the caller.** `tenant_session(worker_id=...)`
   validates it and sets `app.current_worker`, next to
   `app.current_actor_kind` and `app.current_actor_subject`. The validation
   is the possession rule, now in one function (`agent_workers.admit`, which
   `task_leases.resolve_holder` also calls): the worker is in the workspace,
   open, and opened by the credential asking. Anything else is
   `worker.not_found`, so another session's worker never becomes the author of
   a write and the answer does not say whether it exists.

2. **The database stamps it.** Migration 0079 adds `worker_id` to
   `entity_revision`, `activity_log` and `capability_tokens`, written by a
   `BEFORE INSERT` trigger from `app.current_worker` and by nothing else: a
   value an insert carries is overwritten. No service passes the worker by
   hand. No foreign key, like `actor_subject_id`: the log is append-only.

3. **Each surface accepts it once.**
   - MCP: `worker_arg.Registry`, the registry's `tool` decorator, gives every
     write tool a keyword `worker_id` and puts it where `server._tenant` reads
     it. A tool is a write by its declaration: a bound operation's kind, a
     hand-written tool's scope (a read only when every key satisfying it is a
     `:read` key). `execute_tool` reaches it through the tool's own schema.
     The server instructions say to pass it on every write.
   - REST: the `X-Mycelium-Worker` header, read by every tenant dependency
     and by `POST /notes/quick-create`.
   - CLI: `$MYCELIUM_WORKER` in that header on every write (not on reads, so
     a variable that outlived its worker does not break them; not from a
     terminal unlocked by the person, whose writes are their own; not on the
     `worker` commands). `--worker` overrides it for the call.
   - Browser extension: its credential, minted by the device ceremony
     (ADR-0059), is an assistant's agent token, so it is asked like any
     other. Its background opens one worker per browser session, workspace
     and credential (`extension/src/bg/api.ts`), sends it in the header on
     every write and on no read, closes it on Disconnect, and on
     `worker.not_found` (the server closed it as idle) opens another and
     repeats the write once: the refusal comes before the write runs. Not
     one per panel, which opens and closes without the browser reliably
     saying so; not one minted by the ceremony, because the credential is
     account-bound and reaches every workspace of its holder while a worker
     belongs to one, and it lives 90 days while a worker idle for 6 hours
     is closed.
   - Capability tokens: the minting call's worker is on the row, and the
     redemption declares it against the agent token that minted it.

4. **One call is one worker.** A possession verb that names a worker in its
   arguments uses the call's when it names none, and is refused with
   `worker.mismatch` when it names a different one, rather than recording the
   lease under one session and the writes under another. A verb's own worker
   on a call that declared none is declared at that point. The record of a
   change of state (`task_moves`) reads its worker from the same setting,
   `app.current_worker` (migration 0084): `task_leases.arm_move` takes no
   worker, so no path that moves a task, a change of project included,
   can record the move under a worker other than the call's. The record of
   a check (`task_verifications`) and an escalation (`task_escalations`)
   read it from there too: `verifications.record` takes no worker, and an
   escalation names one by hand (`on_behalf_of`) only where the caller is
   not the holder it is about, the sweep ending a possession nobody renewed
   and a renewal refused for a spent budget. A send-back recorded by a
   change of project named no worker while its move named the call's
   (third verification of 06283377, 2026-12-11).

5. *(Amendment proposed 2026-12-13 by [ADR-0121](0121-a-run-executes-in-a-client-of-the-hub.md):
   this holds while the server hosts executions. When the in-process runtime
   retires, a hosted executor opens its own worker with its delegated
   credential, like any client, and once the Telegram assistant becomes an
   executor `mint_hosted` has no caller.)*
   **The server mints the worker of an execution it hosts.** A dispatched
   run and a Telegram turn are a model's work with no credential of its own,
   so no client opens them a worker, and one opened on the person's session
   would be the person's. The server is their host: `agent_runtime.start_run`
   and `assistant.run_turn` mint one per run and per turn
   (`agent_workers.mint_hosted`), arm it for the execution and close it when
   the execution ends. It is bound to the execution (`hosted_kind`,
   `hosted_key`, migration 0079) and to no credential: no caller can name it
   from any door, the person's own session included (`belongs_to`), so it is
   never one of the person's workers though it carries no token. Its model
   and provider are what the server knows: the run's executor; none for a
   Telegram turn, whose model is known only once it answers.

6. **A model does not write on a task without a worker.** When
   `task_lease_required_for_agents` is on, `tenant_session` and `with_actor`
   arm `app.task_write_needs_worker` for a model that named none: one with a
   credential of its own, a dispatched run, a Telegram turn. Triggers on
   `tasks` and on `comments` anchored to a task refuse the write (SQLSTATE
   MW005, `task.write.needs_worker`, 403), whatever door reached the
   database. An update that changes only the derived `actual_start` is not a
   write on the task: it is the marker a time entry sets, allowed to a grant
   (`time:log`) that cannot open a worker. A person is not affected, nor the
   server, nor a capability a person minted.

7. **`attribution.writes_by_workers(session, worker_ids, since)`** reads the
   tasks and notes those workers wrote from both tables, a comment counted for
   its task or note and a note part for its note, through partial indexes on
   `(worker_id, time) WHERE worker_id IS NOT NULL`, built concurrently.

## Consequences

- An agent writing on a task must open a worker first and pass it. Agents
  that already followed ADR-0063 have one; the CLI sends it once
  `eval "$(mycelium worker open)"` has run, the browser extension once it
  has opened its own (2.6.5). The extension of 2.6.4 and earlier is
  refused on every capture and edit of a task until it is updated, a break
  the person accepted on 2026-12-11 rather than exempt its credential. It
  shows the server's sentence as it comes, so its refusal keeps the code
  and is worded for it: update the extension (migration 0083,
  `credential_is_browser_extension`, asked only on the refusal's path). A
  legacy integration writing tasks
  with an agent token and no worker is refused until it opens one, or until
  the setting is turned off, which is the rollback.
- The registry's write tools publish one more argument: 33,000 bytes over
  the 176,863 of the registry's input schemas (measured), after shortening
  its description and publishing it as a string with an empty default rather
  than an optional one (56,000 for the first form). Over the HTTP surface a
  caller pays it only for the tools it describes.
- `with_actor` does not carry the caller's worker into its window: a run's
  rows are the run's, written as the worker minted for the run.
- The sessions row and the escalation for a stall can read a session's writes
  with one indexed query.

## Alternatives rejected

- **Passing the worker to each service.** Every write service would take a
  parameter and pass it to `audit.log` and `entity_revisions.append`. A new
  service that forgot it would write unattributed rows, silently; the
  transaction setting is read by the database on every insert and cannot be
  forgotten.
- **Exempting the models with no credential of their own.** The first version
  of this record asked a worker only of a model with a token, because a
  dispatched run and a Telegram turn cannot open one. Their writes then named
  no session, and two runs on one task could not be told apart. The server
  hosts both executions, so it mints their worker itself instead.
- **Letting a run or a turn open a worker on the person's session.** The
  worker would carry no token, which is what a person's own worker looks
  like, and the person's session could name it and write as the run.
- **A connection-level session id for MCP.** The transport is stateless since
  the 2026-07-28 revision, the choice ADR-0063 already made for possession.
- **Refusing in the audit writers.** The write that records an act must
  never fail it; the refusal is on the act's own table.

## Limits

- Coalescing of revisions on the web channel keys on the editor and the edit
  session, not on the worker; only a person writes on that channel.
- `writes_by_workers` does not resolve the satellites of a task or a note
  logged under their own id (checklist items, relations, links), nor memory
  blobs; what was written before migration 0079 names no worker.
- A write tool that declares a `worker_id` of its own keeps the parameter,
  and its value is the call's worker. For `worker_close` that is the worker
  being closed, which a model may close only if it is its own: over MCP a
  second close of an already closed worker is refused as not found, where
  it used to answer that nothing was left to free. REST and the CLI close
  without naming the worker as the call's, and stay idempotent.
- The refusal guards the rows of `tasks` and `comments`. A model's write on
  another table hanging off a task (a time entry, a checklist item, an
  attachment) is refused only when it also writes the task's row: a time
  entry that moves the task's actual start is, one that does not is not.
  What such a write logs is still stamped with the worker named, when one is.
- The stdio transport was not asked for a worker until 2026-12-09: a model
  there held the person's session token, and a worker it opened would have
  been the person's. Closed by task 6568cd4d: stdio now calls with an agent
  token read from its environment (ADR-0066, amendment rewritten
  2026-12-09), its sessions are `mcp_token`, and its writes name the worker
  it opened, as over HTTP. The rows stdio wrote before carry no worker.
- A capability a model minted without a worker writes with none and is
  refused on a task like the model would have been.
