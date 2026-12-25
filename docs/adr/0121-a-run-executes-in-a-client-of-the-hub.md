# ADR-0121: A run executes in a client of the hub, and the in-process runtime retires

Status: Accepted (2026-12-13, by Angelo in session; proposed the same day;
task 87721310, project mycelium, branch execution-plane-adr). Amended
2026-12-17 (task da64d473) and 2026-12-22 (task b2d8e3c7, corrected on
2026-12-23 by task 79a49280). Amends [ADR-0025](0025-work-orchestration-resource-scheduling.md)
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
[ADR-0134](0134-delivering-is-not-observing.md) (accepted 2026-12-25, not
built yet) adds what an agent does with its tools to the events a driver says,
and says who hands the model its texts in a session that is driven.

This record decides where an agent's work on a task runs: in an executor that
is a client of the hub, with an identity of its own, never in a process of the
hub. It names the six primitives the hub must have before any executor it
hosts can be trusted with work, says how the engine inside an executor is
chosen and where its code lives, and retires the in-process runtime once an
executor has replaced it. Its amendment of 2026-12-17 replaces dispatch
approval with assignment to an agent identity, retires the runtime at once,
says how P5 forwards a call and that a subscription session never passes
through it, and says which engines the trial compares. Its amendment of
2026-12-22 adds a third executor: an orchestrator on the person's machine,
which starts agents, of any service that has a driver, on orders the person
gives in Mycelium and carries their permission prompts back to the person.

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

(Amended 2026-12-22: a third kind, the orchestrator on a person's machine.)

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

## Amendment (2026-12-22, task b2d8e3c7): an orchestrator on the person's machine starts agents on orders from Mycelium

Approved by Angelo on 2026-12-22, in session, on the analysis in Mycelium
note 2cbc080e (answer "1"), with his requirement of the same day that the
system "must be extensible to other services, not only claude and agy".
Corrected on 2026-12-23 (task 79a49280, approved by Angelo the same day),
before any of the orchestrator was written: what was wrong, and the
measurements that showed it, are under "What the correction changed" below.

**Context.** Angelo asked to start agents and instruct them from Mycelium
without going to a terminal, through a service shipped with the CLI, and to
see and control what happens from another terminal, the CLI and the web app.
Decision 1 knows two executors: a session a person starts in a terminal,
and a hosted service that runs on the workspace's keys. Neither fits. The
first needs the terminal; the second does not reach the person's folders,
tools and subscriptions, and waits for P2, P4, P5, P6, the contract and the
trial. Task c0010da1 had already chosen how a session started by the hub is
driven, and left the code to its first consumer. This is that consumer.

Measured on 2026-12-22 on one Linux machine (Claude Code 2.1.355, agy
1.6.2, the CLI installed there):

| what was tried | what happened |
|---|---|
| `claude --bg` in a trusted folder | the session was on the sessions list, with its prompt and answer, and had a relay |
| `claude -p` with JSON streams on stdin and stdout and `--permission-prompt-tool stdio`, asked for a write outside its folder | the permission request reached the starting process as a `can_use_tool` control request with the tool, its input and the reason; the refusal written back was applied and the file was not created |
| two such processes killed | their rows stayed open on the sessions list, waiting for the person |
| a killed one resumed by its id with `--resume` | it said what it had been asked and that the call had been refused |
| a folder never trusted | `--bg` refused to start; `-p` started without asking |
| `agy acp`, the `initialize` call | protocol version 1, with load, resume, fork, close and MCP over HTTP |
| the starting process killed while a command ran | the agent did not end: 35 s later it was alive, and the command had completed |
| the agent alone sent SIGTERM while a command ran | the agent and the command ended, and the command's file was never written |
| a message written while a turn ran | the agent took it up in that turn, between two steps, and skipped the step it was told to skip; one result for both |
| `claude agents --json` while a `-p` session was open | the session was listed |
| `agy acp`, one turn, on an account out of quota | the quota notice came as the answer's text, and the turn ended as `end_turn`, the same as a success |

**Decision.**

1. **A third executor: the orchestrator.** `mycelium agent-orchestrator` is
   a process on the person's machine, installed with the CLI, in the
   foreground or as a service of the user. It is a client of the hub:
   outbound HTTPS only, no database credential, no agent framework. The hub
   decides and records; the orchestrator starts, drives and ends sessions.
   It does not plan, and keeps no state of the work: tasks, leases,
   handoffs, questions and checks stay where they are. It runs under one
   CLI profile, so in one workspace, and a lock lets one run per profile.
2. **A service is a driver behind one contract, and the hub holds no list
   of services.** Every driver starts a session, sends a turn, stops the
   session, and yields a closed set of events: session known, turn begun,
   turn ended, permission asked, question asked, plan offered, request
   withdrawn, message taken, background work opened or closed, usage,
   service error of a known kind (signed out, usage limit with the time it
   lifts, session lost), session ended with a cause. The error kinds are what
   lets the page say why an agent is stuck. The
   contract speaks of sessions, never of processes, so a service reached
   through its API fits it as a local program does. What only some services
   can do is a declared capability: resume a session, ask for a permission,
   take a message during a turn, say when it took one, interrupt a turn and
   keep the session. These join the closed capability type of ADR-0078, and
   one that is missing is shown as missing, never imitated. Apart from them,
   a driver declares whether its service may end a failed turn as a success.
   That is a fact about the service, registered with it, and the page shows
   it beside a turn that ended.
   There are three ways to add a service, and none is a release of the hub:
   - an agent that speaks the Agent Client Protocol: an entry in the local
     file with its name and command, served by one generic driver;
   - anything else: a package that publishes a driver in an entry-point
     group, found by presence as the host adapters of ADR-0078 are, and
     failing alone;
   - a driver shipped with the CLI. Claude Code is one, through the
     unmodified `claude` binary with JSON streams under the person's own
     login. agy goes through the generic driver.

   The machine registers the services it can run, each with its models,
   permission modes and capabilities. The hub stores a service's key and
   name as data, shows them and matches a session by the key, and never
   branches on one. This replaces the closed `agent` type that ADR-0078
   chose, and ADR-0079 section 6 with it: measured on 2.6 at 062028bc, a
   new service today needs a change to an enum, a database constraint, a
   capability table and two catalogues, and a release. An order for a
   service its machine did not register is refused, so an unknown name
   still fails.

   Decision 3 keeps engine code out of this repository. A shipped driver
   respects it: it speaks a published interface to a program the person
   installed, and imports no engine. A driver that must import one is a
   package elsewhere.
3. **An order to start is a record, and in this phase only a person writes
   one.** It names the machine, the project, a task or an instruction, the
   service, the model, the permission mode, and whether to work in a
   worktree of its own. Its states: queued, claimed, started, refused with
   a reason, failed, withdrawn, expired, uncertain. It is claimed at most
   once and never started again on its own. An order to a machine that is
   not being heard is refused, and one nobody claims expires, so an agent
   never starts at a time its person no longer expects. One claimed and
   never reported is uncertain, as a message is in ADR-0079, and the person
   decides. Two driven sessions never share a folder, whatever profile
   drives them: an order without a worktree is refused while another holds
   it. The order's record gives its instruction only to its author and to
   the credential that claims it. Once the session starts, that text is its
   first prompt, and is read as every last prompt is (ADR-0079, amendment
   of 2026-12-08): redacted, on the session's row, by the workspace.
4. **The machine sets a ceiling the hub cannot raise.** A local file maps
   each allowed project to a folder and bounds services, permission mode
   and number of sessions. An order outside it is refused with the reason.
   Permission modes are one closed, ordered type of ours: read only, ask
   before acting, edit without asking, never ask. A driver maps each to its
   service's own and registers only those it can honour, so the ceiling
   compares the same thing for every service. "Never ask" is off unless
   the file turns it on. The file is read once at start and may not live
   inside an allowed folder. Folder paths stay on the machine; the hub sees
   project names. This list is the only gate on a folder, since `-p` asks
   no trust question. A driver registers "read only"
   only if it denies every write whatever the service's own settings say. A
   planning mode is not that: measured, the agent wrote its plan's own file
   in it unasked.
   "Ask before acting" does not undo what the person already allows there:
   such a call runs with no question, as in their terminal.
5. **A permission prompt becomes a decision request** (ADR-0122) with the
   session as its subject, written by the server from what the orchestrator
   reports: the tool, its input and the reason. Two options, allow this
   call and refuse it; words typed instead of an option are a refusal, and
   go back to the agent. The server recommends refusing, because it cannot
   judge the call and a refusal can be asked again. **Allow is offered only
   on an input shown whole.** Where it was too long to store, or a secret
   in it was redacted, only refusal is offered, and the page says why: a
   model writes that input, and what the person confirms must be what runs.
   The process waits. Silence never allows, and a request whose session
   ended is withdrawn. Only a person's channel answers; the orchestrator
   reads the answer with the credential that asked. A service that cannot
   ask is started only in a mode where it need not, within the ceiling.

   **A question and a plan are not permissions**, though Claude Code sends
   all three down the same channel, and allow or refuse cannot answer them.
   A question the agent asks its person becomes a decision request with the
   options the agent wrote, and the answer goes back in the call's input. A
   plan the agent offers is shown whole, and approving it lets the session
   leave its planning mode: it is a change of permission mode, checked
   against the ceiling of decision 4 like the mode of an order. A request
   the agent takes back is withdrawn. One call can carry several questions,
   some with more than one choice, while a record of ADR-0122 holds one
   question and one answer: the task that builds this amends that record.
6. **A message from the person is a turn of the person.** The record and
   states are ADR-0079's; the orchestrator writes the text on the agent's
   own input, not in the inbox where it reads as a peer's. During a turn it
   is written at once if the service takes messages then, and otherwise
   held until the turn ends; it is delivered when written, not before.
   Delivered is not read: Claude Code takes a message only when the command
   it is running ends. Where the service says when it took one, the page
   shows that too. **To correct an agent at once, the person interrupts**:
   the turn and its command end, the session stays, and the message opens
   the next turn. (Elsewhere in this record an interrupt is a run that waits
   for a person's answer; this is the person stopping a turn.) It is one gesture, on every interface, offered where the
   service declares it.
7. **One deliverer and one reporter per session.** The orchestrator opens
   the session in the hub and reports it from the driver's events, for
   every service alike. In a session it drives the hooks report nothing,
   start no relay and draw no arm of the ADR-0119 experiment. The hub
   records who reports a session, and a reconcile by a host's hooks never
   closes one the orchestrator reports, because a host's list need not name
   it. A driven session is idle when no turn runs, no background work is
   open and no request of its agent waits: a background command outlives
   its turn, and its end opens a turn nobody asked for. Nobody
   types into it, so the idle signal ADR-0079 waits for before a `wake`
   would never come. Its other condition stays: no wake while a decision
   request of the session is open. A turn that ended says only that: work is
   done when the task is handed over, never because an agent stopped.
8. **Ends are explicit.** The person stops one session, every session of a
   machine, or all of theirs. A stop for a machine that is not heard is
   kept, shown as not carried out, and carried out at its first contact
   before anything else.

   Each local agent runs in a process group of its own. Ending it is SIGTERM
   to the group, a bounded wait, then SIGKILL. The order matters: Claude Code
   runs its commands in sessions of their own and ends them on SIGTERM, while
   a SIGKILL of its group leaves the command running to its end. On Linux
   each agent also runs in a scope of the user's service manager, and an end
   finishes by stopping the scope, which holds whatever left the group.

   **An orchestrator that dies takes its agents with it.** Closing an agent's
   input does not end one that is working, so this is built:
   - run as a service on Linux, each agent's scope is bound to that service
     (`BindsTo`), and the service manager ends it with the orchestrator, a
     kill included. A scope left unbound would have taken the agent out of
     the service and lost this;
   - run in the foreground on Linux, a guard process that holds a pipe from
     the orchestrator stops the scope when the pipe closes;
   - on macOS, and where no scope can be made, the guard ends the group as
     above. A command can then survive a SIGKILL. The machine finds this out
     at start and says so when it registers, never silently.

   At its next start the orchestrator still ends whatever it finds alive,
   for a guard that died too, before it resumes any session: otherwise two
   agents would work in one conversation. It knows its own by pid, start time
   and the machine's boot id, and ends only what its own profile recorded.
   It then resumes by id where the service can, sends nothing, and marks a
   turn that was cut as interrupted for the person to decide.

   To update or stop in order, it first takes no more orders and waits, up to
   a limit, until its sessions are idle in the sense of decision 7; what is
   still working then is ended and its turn marked interrupted. That wait
   comes before the service manager is asked to stop the service, which ends
   the bound scopes at once.

   Every end is reported, killed agents included. To go on in a terminal the
   person stops the session and resumes it there by the id its row shows.
9. **The credential is the CLI's until P4.** With it a process can claim an
   order or register a machine, not write an order or answer a permission.
   Each agent runs in a terminal session of its own with no controlling
   terminal, so the CLI it runs acts as the agent even when the person's
   shell is unlocked (ADR-0084). From an unlocked terminal the CLI writes
   orders and messages: ADR-0079 rejected sending from the CLI because a
   model reaches it, and the unlocked terminal, which came later, is the
   person. A personal workspace is served by a profile signed in there with
   a credential bound to it, as ADR-0101 decision 4 allows.
10. **The work contract is the same.** An agent it starts opens a worker,
    takes its task under a lease and hands it to the verification station;
    another session closes it. A service on the person's own login or key
    calls its provider directly and declares its spend through P2; one that
    uses the workspace's keys calls through P5, and waits for it.

**Phases.** This amendment authorises the first: a person starts, sees,
instructs, answers and stops agents from the web app and the CLI. Taking
work with no order per session needs P6 (task 0089eacf) and spend with a
pause (task d900250c). Machines beyond the person's own, and agents that
start agents, need P4 (task 8ef65960) and delegation (task 8a35f199).

**Consequences.**

- The gap ADR-0079 declares, answering a permission prompt away from the
  terminal, closes for the sessions the orchestrator drives. It stays open
  for a session a person starts in a terminal.
- Mycelium can now cause execution on a person's machine from nothing,
  where until now it could only write to a session already open.
- A restart of the orchestrator costs the turns still running at the limit
  of its wait. They are resumed by id and marked interrupted, never run
  again on their own.
- The hub gains what the corrected decisions need, because its inputs are
  closed and refuse today what they do not name:
  - the new capabilities, and an order to interrupt (2, 6);
  - on a message, that the agent took it (6);
  - on a session, open background work, the known error with the time it
    lifts, and a plan among the things that hold it (2, 7);
  - on a machine's registration, that a stop can leave a command alive (8),
    and which services may end a failed turn as a success (2);
  - requests that are questions or plans (5).

  The task that builds the orchestrator adds each of these with the code
  that reports it, except the last and the plan on a session, which belong
  to the task that carries requests to the person.
- `docs/executor-contract.md` gains the driver contract, with a suite every
  driver runs: a fake service that implements it, refusals and deaths
  included, then each real one behind a flag. The deaths include an end with
  a command running, an agent that ignores SIGTERM and an orchestrator
  killed; the events include a question, a plan and a turn nobody asked for.
- A driver from a package runs with the person's rights, as any program
  they install does. The hub never sends one or names one to install.

**Alternatives rejected.**

- **Background sessions of the host (`claude --bg`).** They outlive the
  orchestrator and can be attached to. But the host's documentation has a
  permission dialog answered only by attaching, a message still arrives as
  a peer's, and it serves one service.
- **The host's own remote control.** It serves one service, through its
  vendor's applications, and knows nothing of tasks, leases or checks.
- **The hub reaching into the machine** over SSH or a terminal
  multiplexer. It needs open ports and the machine's credentials in the
  hub.
- **One adapter per service named in the hub.** What the hub does today for
  the hosts it observes. Every service would be a migration and a release,
  and nobody but this project could add one.
- **Only services that speak the Agent Client Protocol.** One driver and no
  contract of ours. But Claude Code speaks it only through an adapter built
  on the agent SDK, which the provider ties to an API key (amendment of
  2026-12-17, decision 5), and services behind an API do not speak it.
- **The host's hooks as the reporter of a driven session.** They worked in
  the measurement. But a service without hooks would need a second path,
  no hook runs at a kill, and the reconcile that closes a dead session
  later needs a host that lists its live ones.
- **A process per session that outlives the orchestrator**, so an update
  cuts no turn. It keeps an agent at work with nobody hearing it, which
  decision 8 exists to prevent, and the wait before a stop covers an update.
- **Starting a cut turn again on its own.** Only words to the model would
  stand between that and an action done twice.
- **An orchestrator that plans locally.** A second home for the state of
  the work, which no other interface would see.
- **Waiting for the hosted executor.** It answers another need, and would
  turn use a subscription includes into metered spend.

**Limits.**

- **A stolen web session or a compromised hub can start agents** in the
  allowed folders, within the ceiling. The ceiling bounds the damage and
  does not prevent it.
- **Processes of the same user** can read the CLI's token and claim an
  order, or edit the local file before a restart: the boundary ADR-0079
  already accepts.
- **A child can read what its user can read**, the unlocked terminal's
  session file included, unless its host denies it (ADR-0112). The denial
  is configured for Claude Code only on the machines measured.
- **The permission exchange on stdio was observed**, not found in the
  documentation pages read. A test against the real binary, armed by a
  flag, must notice when it changes.
- **Terms of use.** The provider's page admits the unmodified binary under
  a person's own subscription and forbids third parties to route requests
  through subscription credentials. It says nothing explicit about
  unattended use. Read it again before offering this to other people; the
  terms for agy were not read.
- **Without a scope, a child outside the agent's process group** survives a
  stop that had to use SIGKILL. That is macOS, and a Linux machine or shell
  with no service manager of the user.
- **A service may report a failure as a finished turn**, as agy did when
  out of quota. The generic driver cannot tell; the person reads the text.
- **Not measured:** a turn of agy that does work, macOS, and many sessions
  against a subscription's limits. The measurements were made once or a few
  times each, on Linux, on Claude Code 2.1.355 and 2.1.357.

**What the correction changed** (2026-12-23, task 79a49280). Measured on
Claude Code 2.1.357, on Linux, started as decision 2 says:

| what was tried | what happened | what was wrong here |
|---|---|---|
| SIGKILL to the agent's group, or to the agent alone, while a command ran | the command went on in a session of its own and wrote its file, under the person's usual settings too | the first table said both ended. The difference from the day before is not explained: the version, or how it was tried |
| SIGTERM to the agent's group while a command ran | the agent and the command ended within 2 s, and the file was never written | nothing: decision 8 now rests on it |
| the agent asked a question | it came as a `can_use_tool` request marked as needing the person, and the answer written in its input reached the agent | decision 5 had only allow and refuse |
| a plan offered in planning mode | the same channel, with the whole plan; once allowed, the session had left the mode | the same, and a change of mode went unchecked |
| a background command, and the turn ended | the command ended 14 s after the turn, and a second turn opened by itself | decision 7 called the session idle |
| a message written during a foreground command | taken when the command ended, 20 s later; `--replay-user-messages` says when | "a message during a turn already redirects it" was the reason for rejecting an interrupt |
| an `interrupt` control request during a command | the command ended, the session stayed and remembered | the same |
| the orchestrator's stand-in killed, with a guard on a pipe | no agent and no command 3 s later | decision 8 accepted that agents outlive it |
| an agent in a scope bound to a service, and the service killed | the same; in a scope not bound, a stand-in process survived | the consequence that the service manager ends them held only without a scope |
| that service stopped in order, with a stand-in for the agent | the scope had ended before the service heard the signal | the wait for an update has to come first |

Unchanged by it: outbound connections only, allow only on an input shown
whole, a ceiling on every machine, one driven session per folder, drivers
from packages, and the unmodified binary. Other tools drive the same binary
through its vendor's SDK under a person's login. That shows it works, not
that the terms admit it.

**What the hub does now** (2026-12-22, task 9310046b): the records of
decisions 3, 8 and 9, and the hub's half of decision 4. The orchestrator that
calls them, the pages and the CLI commands are tasks of their own.

- **A machine** is registered whole, at each start, by a credential and a
  name: projects by name, seats, and per service its models, permission modes
  and capabilities. The same name under another credential is another
  machine, so no other token of the person is handed its orders. A name holds
  no slash, of a machine, a project (a driven session's too) or a service, and a model at most one
  (`provider/model`): a driver registers a short name for a longer id, which
  cannot be told from a folder. A field nobody declared is refused.
- **Why an order did not start, or a session did not end,** is a value of a
  closed list. A program's own words name folders.
- **Expired and uncertain are read off the clock**, not stored: no sweep has
  to run for an order to stop being startable. A machine is heard for 60 s,
  an order waits 5 minutes, and one taken is uncertain after 2; the measures
  are beside the constants (`services/agent_orders.py`).
- **An order is handed out once, a stop until its outcome is reported.** An
  order lost on the way costs a retry by the person; a stop lost leaves an
  agent running, and one carried out twice does nothing more.
- **Withdrawing an order its machine has already taken** cannot recall it:
  the session it becomes is asked to end as soon as it is reported.
- **Stopping one machine and stopping everything are two operations.** With
  one and an optional machine, a machine left out would stop everything.
- **A stop is a `close` of ADR-0079.** For a session the orchestrator drives
  it outlives the idle sweep and the deletion of messages, and is dropped
  when the person takes the session to a terminal, handed out or not: it
  would end the terminal. One the idle sweep closed is stopped too, for the
  30 days its row's messages are kept, until a stop is carried out. A
  session with neither relay nor orchestrator is listed as one nothing can
  end.
- **An instruction is deleted** with its order, 30 days after its session
  closed, or after the order's last change if it had none. **Not covered:** an
  order a model proposed also stays in the request its person confirmed,
  which ADR-0122 neither rewrites nor deletes and only that person reads. The
  proposal's row, which a model can read back, leaves the instruction out.
- **Not covered:** a machine that signs in again is a new one, and a stop
  waiting for the old one is never handed out. A machine its person removes
  while it starts an order is answered not found, and ends that session.
