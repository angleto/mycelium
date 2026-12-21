# ADR-0121: A run executes in a client of the hub, and the in-process runtime retires

Status: Accepted (2026-12-13, by Angelo in session; proposed the same day;
task 87721310, project mycelium, branch execution-plane-adr). Amended
2026-12-17 (task da64d473). Amends [ADR-0025](0025-work-orchestration-resource-scheduling.md)
(scope point 3 and phase P3: a process of the hub as host of agent runs),
[ADR-0063](0063-possession-is-not-state.md) (possession binds moves only;
optimistic concurrency arbitrates field writes),
[ADR-0115](0115-every-write-by-a-model-names-its-worker.md) decision 5 (the
server mints the worker of an execution it hosts) and
[ADR-0026](0026-telegram-llm-assistant-channel.md) D1 (the in-process
assistant), and updates [ADR-0049](0049-working-memory-delegated-to-the-caller.md).
Affects the proposed [ADR-0027](0027-adjudication-framework.md) (strategies
run through `start_run`) and [ADR-0028](0028-identity-first-addressing.md)
(dispatch to an `ai_assistant` identity). Relates to:
[ADR-0102](0102-a-model-closes-work-it-did-not-author.md) (the non-author
check), [ADR-0083](0083-agent-time-runs-beside-the-persons-and-is-billed-elapsed.md)
(an agent's time), [ADR-0117](0117-stdio-is-a-client-of-the-server.md)
(proposed: a process that is not the server holds no database credential).

This record decides where an agent's work on a task runs: in an executor that
is a client of the hub, with an identity of its own, never in a process of the
hub. It names the six primitives the hub must have before any executor it
hosts can be trusted with work, says how the engine inside an executor is
chosen and where its code lives, and retires the in-process runtime once an
executor has replaced it. Its amendment of 2026-12-17 replaces dispatch
approval with assignment to an agent identity, retires the runtime at once,
says how P5 forwards a call and that a subscription session never passes
through it, and says which engines the trial compares.

## Context

ADR-0025 put "the agent execution runtime" in the scope of the hub (point 3)
and delivered it as phase P3: a scheduled `llm_agent` task triggers a run in
`mycelium_worker`, driven against the hub's own MCP surface. ADR-0115
decision 5 follows from it: "the server is their host", and
`agent_workers.mint_hosted` mints the worker of each run and each Telegram
turn. ADR-0026 D1 put a second model loop in the API process for the Telegram
assistant.

Measured on 2026-12-13 (2.6 at 254caa12; production counts are for the
workspaces the measuring credential reads):

- The runtime is `services/agent_runtime.py`: twelve steps at most
  (`MAX_STEPS`), no checkpoint, no resume, no subagents, no file system, no
  compaction, no person in the loop inside a run. `start_run` is called by the
  dispatch loop (step 5, approved requests), which runs in `mycelium_worker`
  (`worker/src/mycelium_worker/dispatch.py`), by `POST /tasks/{task_id}/run`
  and by the MCP tool `agent_run_start`, the last two carrying the run inside
  the API request. The `/agent-runs` routes and the tools `agent_run_get`,
  `agent_runs_list` and `agent_run_cancel` read and cancel runs. Handoffs are
  consumed by `start_run`.
- Both host processes hold the database credential; that, more than which of
  the two runs the loop, is what makes the runtime part of the hub.
- It has never served: zero runs. Of 367 dispatch requests none was ever
  approved, the last created on 2026-11-13. The production configuration
  points the open model at a 3B local model; `start_run` accepts a provider,
  but no caller passes one and the default is the server's `get_llm()`.
- Meanwhile the work is done by sessions that are already clients of the hub:
  a coding agent on a person's machine opens a worker, takes a task with
  `task_pull`, writes under its lease, and hands the task to the verification
  station, where another worker closes it (ADR-0102).

What the runtime lacks is a whole harness: durable state and resume,
subagents under a shared budget, a file system the next session can read,
context compaction, a person's confirmation inside a run. Building that in a
process of the hub binds the core to an agent framework's dependencies and
release cadence, gives a model loop the database credential, and, on the two
request paths, puts long, memory-heavy loops in the process that serves every
request.

Running work outside the hub, as the sessions already do, exposed what the
hub does not yet enforce for a client that may crash, resume or be replaced
mid-step. Measured on the same commit:

- A lease's fence is checked only on renewal, and only when the client
  presents it (`task_leases.renew`). `add_comment` and `update_task` read no
  lease; the one possession check, `assert_may_move`, guards transitions, as
  ADR-0063 decided ("optimistic concurrency remains the arbiter of field
  writes"). A worker whose lease expired and was taken by another keeps
  writing comments, the description and the checklist.
- A renewal checks seconds only (`escalations.renewal_over_budget`); tokens
  and credits are declared at the end of possession and checked after spend.
- Writes accept a caller's `operation_id`. The runtime derives one per step
  (`agentrun:{run}:{step}`) for metering only; no write is keyed by the step,
  so a resumed step repeats its effects.
- A client cannot call the model with the workspace's keys:
  `llm_resolver.resolve_llm` needs a database session and decrypts the keys.
- No credential identifies an executor the person has entrusted with a
  workspace; the account-wide credentials do not reach a personal workspace.
- An approved dispatch is executed by the loop in `mycelium_worker`; `pull`
  does not read it.

## Decision

### 1. The hub coordinates; an executor runs

A run on a task executes in an executor: a process that is a client of the hub
over its public surfaces (MCP or REST), with an identity of its own and no
database credential, never in the API process or in `mycelium_worker`. The
core imports no agent framework. An executor takes work as every client does
(a worker, `task_pull` or `task_lease_acquire`, the lease), writes under its
lease, and hands the task to the verification station; it never closes its
own work (ADR-0102).

Moving the runtime from one process of the hub to another does not satisfy
this rule: the criterion is the client's position, not the process name.

An executor is either a session a person runs (a coding agent on their
machine) or a hosted executor: a service we deploy, separate from the hub,
that runs unattended. Both obey the same contract (decision 4).

The record behind this boundary is ADR-0026's alternative C, an external host
over MCP, which ADR-0026 judged the most composable and deferred until a
second MCP server was live. That condition holds now. ADR-0117, still
proposed, supplies the other half for the stdio transport, and this record
adopts it for executors independently: an executor holds no database
credential.

### 2. Six primitives of the hub come before any hosted executor

Each closes a hole measured above. P1 and P3 already matter to the sessions
running today.

- **P1. A worker that does not hold the live lease does not write on the
  task while another worker holds it.** "On the task" is the task row and its
  content (title, description, checklist, fields, tags other than the
  project), its comments, its dependencies, and the objects an executor writes
  as the task's work through the hub's file-system surface (the task's work
  note and its attachments). Memory written on the agent channel is not on the
  task and is attributed, not gated. The rule lives in the database, beside
  the rule that refuses a model's writes while the task waits on an
  escalation, so one definition covers every surface. The contract is on
  identity: the hub knows which worker writes and which holds the lease, and a
  client presents no fence. Optimistic concurrency still arbitrates between
  writers P1 admits.
- **P2. Spend is reserved and accounted during possession**: an operation to
  reserve and one to settle tokens and credits against the live lease, and a
  renewal refused when credits are spent, not only seconds. An executor's
  elapsed time is an agent's time as ADR-0083 bills it.
- **P3. An effect repeated on resume applies once**: an idempotency key the
  executor derives from task, verification round, step and tool call, accepted
  on every write an executor can make under a lease, kept while the round is
  open. A repeat from a worker that no longer holds the lease is refused by
  P1, not served from the cache.
- **P4. An executor's credential is a delegation**: granted by a person, in a
  session of theirs, to a named agent, for one workspace (the personal one
  included), for classes of acts, with an expiry, a budget for acts outside a
  lease, and a revocation that releases the executor's leases. Every write it
  makes is recorded as the executor's on the person's behalf.
- **P5. A hosted executor calls the model through the hub** when it uses the
  workspace's keys. The keys never leave the server. A call made for a task is
  refused unless the caller holds the task's lease, and reserves and settles
  through P2; a call made for no task (a conversational turn) is admitted only
  under a delegation class that allows it and is charged to the delegation's
  budget. The hub passes prompt caching to the provider. An executor with keys
  of its own may call its provider directly and settles its declared spend
  through P2. This is the only model gateway the hub runs. (Amended
  2026-12-17: it forwards bytes when the formats match, and a coding agent on
  a person's subscription never passes through it.)
- **P6. An approved dispatch is the permission to take the task** for the
  executor identity it names, read by `pull` in the same query that skips
  locked rows, and it replaces the loop's in-process execution: the loop stops
  calling `start_run`, so one approval never runs a task twice. Who may
  approve, and that no identity approves for itself, is decided before P6
  ships. (Amended 2026-12-17: P6 is assignment, and no approval exists.)

### 3. The engine is chosen by a measured trial, and lives outside this repository

(Amended 2026-12-17: the candidates are the coding agents the person runs and
one framework used as a library.)

The engine inside a hosted executor (the loop that plans, calls tools, spawns
subagents and keeps state) is not chosen in this record. Four candidates run
the same conformance suite (decision 4) and then a sample of real tasks
declared before the trial; the measures are the suite, closes accepted by the
verification station, send-backs by cause, cost per task, dependencies and
their conflicts with this repository's pins, licence, and default telemetry.
A person decides on the result. Because the contract is the same, a later
change of engine is a change of executor, not of hub.

This repository ships the contract, the suite and a reference executor with
no agent framework. Engine-specific code (the trial's adapters and the hosted
executor) lives in a separate repository, `mycelium-executor`, owned by the
owner of this project and private, all rights reserved, until its owner
decides to publish it under a licence of their choice. The hub never imports
it; the executor depends on the hub only through its public surfaces and the
contract.

### 4. One contract, one suite

The executor contract is a document in `docs/` with a conformance suite that
runs against a real hub on real Postgres, in CI, against a minimal reference
executor whose steps are written by hand. Its clauses: identity and
credential (P4); pull and lease on identity (P1, P6); derived idempotency
(P3); the model call and spend (P5, P2); handoff on drain; an interrupt becomes
a person's confirmation with a deadline; run state as in decision 5; a
malformed tool argument comes back to the model as a refusal with a stable
code. One case per clause: pull under a lease; a write and a model call
refused to a worker that lost the lease; a kill mid-step and a resume with no
effect applied twice; the budget held with parallel subagents; an interrupt
as a confirmation with a deadline; handoff on drain; a delegation revoked
mid-run.

### 5. Run state

The state an engine keeps between steps is deleted with its task and its
workspace, encrypted at rest, and has exactly one writer: either checkpoints
written with a compare-and-set on (lease, step), so a resume by a worker that
no longer holds the lease cannot write and two resumes under the same lease
cannot both extend the same step, or rows in the hub's database under the
transaction that checks the lease (row-level security and deletion for free,
at the price of hosting execution state in the hub). The trial picks one.

### 6. Two levels of delegation

A subagent inside an executor isolates context and stays within its parent's
lease and budget; the hub does not see it. Delegation that deserves its own
check is a child task with its own contract, taken under its own lease and
closed at the verification station. The second is where a subagent becomes
work with possession, handoff and verification.

### 7. The in-process runtime retires after a hosted executor replaces it

(Amended 2026-12-17: it retires now, decoupled from the hosted executor.)

When a hosted executor passes the conformance suite in production, the hub
stops hosting runs (task 5e163aa7):

- removed: `agent_runtime`, `start_run`, `POST /tasks/{task_id}/run`, the
  `/agent-runs` routes, the four MCP `agent_run` tools, and the in-process
  `llm_agent` executor kind; the dispatch loop's step 5 is already replaced by
  P6;
- handoffs are read by the executor at take instead of being consumed by
  `start_run` (in place since 2026-12-19: the take of a task returns them in
  its context and marks them consumed in its own transaction,
  [ADR-0126](0126-a-task-hands-its-context-to-whoever-takes-it.md));
- the rows of past runs are archived, not deleted;
- the local model the runtime was configured with retires with it where
  nothing else uses it.

Until then the runtime stays as it is and receives no new work beyond fixes a
person asks for. Its open defects wait on this record: if it is accepted, a
defect of the runtime alone closes with the runtime, and a requirement it
carries for executors moves to the contract (a malformed tool argument
returned as a refusal); a rule about executors that cannot run is restated for
executors without a live delegation.

The Telegram assistant (ADR-0026 D1) follows the same rule once P4 and P5
exist: it becomes an executor holding a delegation from the person, its
turns call the model under the conversational class of P5, and `mint_hosted`
loses its last caller. Until then D1 stands.

## Consequences

- ADR-0025: scope point 3 and phase P3 no longer place the agent runtime in a
  process of the hub; the hub's part of P3 is the six primitives and the
  contract. Scheduling, admission and dispatch requests remain the hub's.
- ADR-0063: possession now binds a model's writes on a task, not only its
  moves. Optimistic concurrency remains the arbiter between the writers
  possession admits.
- ADR-0115 decision 5 holds while the hub hosts executions and loses its
  object with decision 7: a hosted executor opens its own worker with its
  delegated credential, like any client.
- ADR-0102: the principal of an executor's work is its delegated identity,
  recorded on its worker and on every write it makes; `agent_runs`
  (`principal_identity_id`) is history once archived. The rule that the
  author does not close is unchanged.
- ADR-0027 (proposed): strategies that need a model run in an executor and
  call the model through P5, not through `start_run`.
- ADR-0028 (proposed): dispatch to an `ai_assistant` identity becomes
  dispatch to an executor's delegated identity (P6).
- ADR-0049 holds: an executor's working memory stays with the executor. A
  hosted executor we deploy makes the "long autonomous loop" profile, which
  ADR-0049 judged not ours, ours as a separate service, not as server-side
  session state. What must outlive a run is written to the task's work note
  and attachments under P1 and P3.
- The hub's dependencies do not grow with an engine, and an engine's failure
  or memory does not reach the hub's processes.
- Cost, counted on the work: six primitives (three with a theorem in
  `theory/` before the code), one contract with its suite and reference
  executor, one trial, one hosted service in a new repository, one removal.

## Alternatives rejected

- **Give the in-process runtime a capable model and grow the harness in the
  hub.** Rejected: it binds the core to an agent framework's dependencies and
  release cadence, gives a model loop the database credential, and still needs
  P1, P2 and P3 for resume and spend, which is most of the work.
- **Move the runtime into `mycelium_worker` only.** It is already there for the
  dispatch path. Rejected: that process holds the database credential and
  ships with the hub, so it changes neither of the two reasons above.
- **Choose the engine in this record.** Rejected: of the four candidates, two
  were read in their code and neither coordinates work across processes or has
  a non-author check, each with a different measured defect; the other two were
  read only in their documentation. No measurement yet separates them against
  this hub's contract.
- **Let a hosted executor use the workspace's keys directly.** Rejected: the
  keys would leave the server, and `resolve_llm` needs the database
  credential an executor does not hold. P5 keeps the keys in the hub.
- **Fence passed by the client on each write.** Rejected in favour of
  identity: the hub already knows the writing worker (ADR-0115) and the
  holder, so a client cannot forget or forge the check, and the rule sits in
  one place in the database.
- **Keep execution state only in an engine's own checkpoints, with their
  default write semantics.** Rejected: measured on one engine's checkpointer
  over SQLite, two concurrent resumes of the same run both completed and one
  was lost from the main line without an error. Decision 5 requires a single
  writer.
- **Engine code in this repository.** Rejected: the hub would carry an engine
  and its dependencies, and a change of engine would be a release of the hub.

## What this does not cover

- Which engine: the trial.
- Who may approve a dispatch: no object since the amendment of 2026-12-17.
- Whether the Telegram assistant's turn justifies the cost of a separate
  deployable before P4 and P5 exist: not measured; D1 stands until then.
- The model of work (contracts, handoff, context package, liveness): the
  orchestration epic, unchanged by this record.
- The amendments are recorded as dated notes inside the amended records and
  in the index, the form this folder uses.

## Amendment (2026-12-17, task da64d473): assignment instead of approval, the runtime retires now, how P5 forwards, the trial's candidates

Approved by Angelo on 2026-12-17 with the package of a study of
orchestration across hosts and models (Mycelium note d7ebaab2, §3 and §6,
answer "1"); written on 2026-12-21.

**Context.** Three things measured after this record was accepted change
or complete four of its decisions.

- The dispatch approval P6 was built on has never been used: of 367
  dispatch requests none was approved (Context above). A task already says
  who is to work it, by its assignee, and the hub already knows each
  agent's identity (ADR-0115).
- Decision 7 kept the in-process runtime until a hosted executor replaced
  it. The runtime has served zero runs and receives no new work, and the
  hosted executor depends on P1 to P6, the contract and a trial, none of
  which is the runtime's. Keeping it meanwhile keeps a model loop holding
  the database credential, 817 lines (`services/agent_runtime.py` on 2.6
  at c17eadaa), and the local model it was configured with.
- P5 already serves only the workspace's keys, but does not say what happens
  to a coding agent that brings no key because it runs on a person's
  subscription, nor how a call is passed on. Measured in the study: routing
  a coding agent that runs on a person's subscription through the hub's
  gateway would turn usage the subscription already includes (about 1 700 USD a
  week of list price, on the person's own sessions) into metered spend on
  the workspace's keys. The translation library read in the study also
  drops request parameters and streaming events it does not model, so a
  gateway built on it cannot pass a provider's own features through.

**Decision.**

1. **P6 is assignment, not approval.** A task assigned to an agent identity
   is taken only by that identity: `pull` does not offer it to another, and
   `task_lease_acquire` refuses it to another. The gesture "approve a
   dispatch" does not exist; `dispatch_requests` and `executors` go to the
   archive with their rows kept, and nothing writes them again. The open
   question "who may approve, and that no identity approves for itself"
   (decision 2 and What this does not cover) has no object any more.
2. **The in-process runtime retires now** (task 5e163aa7), decoupled from
   the hosted executor. The removals are the ones decision 7 lists; the
   rows of past runs are archived; its open defects close with it, and a
   requirement it carries for executors moves to the contract, as decision
   7 already says.
3. **Handoffs after the retirement.** The take of a task returns its
   handoffs in its context and marks them consumed in its own transaction
   ([ADR-0126](0126-a-task-hands-its-context-to-whoever-takes-it.md)), so
   nothing depends on the runtime for that, and the runtime's own
   consumption at its start goes with it.
4. **P5 forwards, and a subscription never passes through it** (task
   06811aa5). It still serves only calls made on the workspace's keys. A
   coding agent on a person's subscription calls its provider directly and
   declares its spend through P2. When the caller and the provider speak
   the same wire format, the hub forwards the bytes, so prompt caching and
   every parameter pass through; it translates only when they differ. A
   translation library is adopted only for that case, and then also in the
   core, so that one place defines how consumption is counted; it is pinned
   in the lock and tested against fake providers at the HTTP level.
5. **The trial's candidates** (decision 3, task 931e132c) are the coding
   agents the person already runs, each driven as it is published, and one
   agent framework used as a library. The agents that speak the Agent Client
   Protocol are driven through it; Claude Code is driven through the
   unmodified `claude` binary, because the provider's terms tie its agent SDK
   to an API key while a person's subscription admits the binary. Anything
   that bundles that binary runs as a separate process and never enters
   Mycelium's images. The candidates are named in the trial's task, not here.

**Consequences.**

- Task 0089eacf (P6) is rewritten from the approval it was built on to
  assignment; the dispatch loop's step 5 and the approval routes go with
  the archive.
- Task 5e163aa7 no longer waits for the hosted executor or for any task of
  its chain; the runtime-only defects wait on it.
- ADR-0025's dispatch requests become history; scheduling and admission
  remain the hub's.
- ADR-0028 (proposed): dispatch to an `ai_assistant` identity becomes
  assignment to it.
- The Telegram assistant (ADR-0026 D1) is unchanged by this amendment: it
  still becomes an executor once P4 and P5 exist.

**Alternatives rejected.**

- **Keep dispatch approval and decide who approves.** Rejected: a gesture
  nobody has used in 367 requests, guarding a choice the assignee already
  expresses.
- **Keep the runtime until the hosted executor passes the suite.**
  Rejected: it serves nothing in the meantime and keeps a model loop with
  the database credential alive.
- **Route every host through P5 for one place of accounting.** Rejected:
  the cost above, and P2 already accounts a direct call's declared spend.
- **Translate every call through a library.** Rejected: what it drops is
  exactly what forwarding keeps.
