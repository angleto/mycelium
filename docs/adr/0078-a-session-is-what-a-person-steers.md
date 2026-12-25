# ADR-0078: A session is what a person steers, and it says when it needs them

Status: Accepted (2026-11-26, Angelo approved phases A, B and C as proposed)
Relates to: ADR-0063 (possession, and the worker it introduced), ADR-0049
(working memory stays with the caller), ADR-0072 (a credential predicate, and
the one-model-two-workers limit), ADR-0067 (an instruction is a comment
assigned to an agent), ADR-0068 (one operation registry for REST and MCP).

This record decides what Mycelium shows a person who runs many coding-agent
sessions at once, and how it learns it. The sessions page has to answer three
questions: which sessions exist, which one needs me now, and what each one is
working on. It records what was measured on 2.4.26, the decision (a session
entity above the worker, published by the agent host's hooks, joined to the
agent's worker by a secret only that session was given), the CLI and web
surfaces, the phases, the alternatives rejected, and what the design does not
cover. Its amendment of 2026-12-08 lets the person who opened a session close
it, and makes the row list the tasks the session touched in its last turn. Its
amendment of 2026-12-13 marks a held task its holder has not written on for
thirty minutes. Its amendment of 2026-12-17 turns the agent host into a
contract with declared capabilities discovered by presence across Claude Code,
Codex, Gemini CLI, and Antigravity (``agy``), widens ``agent_sessions.agent``
and adds ``agent_sessions.model``, surfaces host, model, and missing
capabilities on the sessions page and ``workers_list``, and keeps proprietary
Claude Code binaries and ``claude-agent-sdk`` out of Mycelium images.
Since 2026-12-22 the service that runs a session is what its opener declares
(key, name, capabilities), no longer a closed type.
[ADR-0127](0127-a-session-is-told-at-its-start-what-there-is-to-do.md) has the
start hook carry, beside the join key, what the server composes for the start.
[ADR-0134](0134-delivering-is-not-observing.md) (proposed 2026-12-25) keeps the
promise that a hook never fails the session for observing only, and lets the
hooks deliver text to the model and refuse a call; see the last amendment.

## Context

Angelo, 2026-11-26: he runs many Claude Code sessions in parallel, one per
project, each in a tmux window, and follows them by switching windows to see
which is waiting for input. Mycelium was meant to help with this and does not:
on the web the sessions "are not understandable or useful, they look like an
API exposed at random on the UI".

Measured on 2026-11-26, on his machine and on production:

| what | measured |
|---|---|
| Claude Code sessions alive on the machine (`claude agents --json`) | 12 (10 interactive, 2 background) |
| Mycelium workers open in the workspace (`workers_list`) | 3 |
| of those 3, rows with a label | 2, both free text the agent made up (`cc-mycelium-2026-11-26`) |
| fields a row shows | label or a uuid prefix, "seen at", tasks held |
| fields a person needs and no row shows | project, machine, whether it needs them, since when |
| where the panel lives | a collapsed `<details>` on the tasks board, no route, no navigation entry |

The panel renders `WorkerOut` field by field, and `WorkerOut` is the shape of
a possession primitive. A worker exists to tell sessions apart for leasing
(ADR-0063); it is opened only by an agent that is about to take a task, so a
session reading, reviewing or waiting for permission has none. The panel
cannot answer "which one needs me", because Mycelium is never told.

What the agent host already knows, measured and checked against the Claude
Code documentation on 2026-11-26:

- `claude agents --json` lists every live session on the machine, interactive
  ones included, with `status` in `busy | waiting | idle` and, when waiting,
  `waitingFor` (`permission prompt`, `input needed`, ...). Walking each `pid`
  up to a tmux `pane_pid` mapped 10 interactive sessions out of 10 to their
  pane. It is a research preview and its shape may change.
- Hooks fire on the transitions: `SessionStart` (startup, resume, clear,
  compact, fork), `UserPromptSubmit`, `Notification` with
  `permission_prompt` (after the prompt has waited about six seconds) and
  `elicitation_dialog`, `PostToolUse`, `Stop` (not on a user interrupt),
  `StopFailure`, `SessionEnd`. A hook may be `async` and then blocks nothing.
  `SessionStart` may inject context into the session and persist environment
  for its shell commands (`CLAUDE_ENV_FILE`).

One constraint decides the shape. The hooks run the CLI, whose credential is a
bare token. The agent reaches Mycelium through the MCP connector, whose token
is bound to an assistant. `agent_workers.belongs_to` refuses to let one act
under a worker the other opened, and that refusal is correct: it is what makes
the close-check record unforgeable (ADR-0072). So one Claude Code session
involves two credentials, and the thing a person steers is not either of their
workers.

## Decision

### 1. A session is its own entity, and a worker may belong to one

`agent_sessions` is a new org-scoped, RLS-protected table: one row per
agent-host session, opened by the host's hooks. It carries:

- `host_ref`: the host's own id for the session (Claude Code's `session_id`),
  as the retry key per opening credential, so a resume or a lost reply finds
  the same row. Never an authority input, and never matched across
  credentials.
- `agent`: the key of the service that runs it (`claude_code`, for one). It
  was a closed type; since 2026-12-22 (task 693520a9, migration 0120, decided
  in [ADR-0121](0121-a-run-executes-in-a-client-of-the-hub.md)) it is data:
  whoever opens the session says the key, the name a person reads
  (`agent_name`) and the capabilities. The database bounds the key's form and
  reserves `unknown` for a worker that joined no session; the server matches
  a session by the key and never branches on it. An opening that sends the
  key alone, as a CLI released before does, is accepted: it keeps what an
  earlier opening declared, and with nothing declared the page says so
  instead of listing gaps.
- `reported_by`: who reports the session, its host's hooks or the
  orchestrator of ADR-0121, as the last opening said. A reconcile confirms
  and closes only the sessions of its own reporter.
- `project`: the basename of the git toplevel, else of the working directory.
  Never the path: a path carries the user's home directory into a store every
  member of the workspace reads.
- `machine`: a label for the machine, the short hostname unless
  `MYCELIUM_MACHINE_LABEL` overrides it.
- `title`: the host's name for the session when it has one, decoration
  only. Claude Code does not pass it to hooks; `mycelium sessions` fills it
  from `claude agents --json`, so it is empty until that runs once.
- `attention`: a closed type, `working | blocked | your_turn`, with
  `attention_since` and, for `blocked`, `blocked_on` (`permission | question`).
- `opened_at`, `last_seen_at`, `closed_at`, `closed_reason`.

`agent_workers` gains a nullable `session_id`. A worker belongs to at most one
session; a session may have several workers (the agent's over MCP, the CLI's
in the session's shell).

### 2. The agent's worker joins the session by a secret only that session holds

Opening a session returns a `join_key`: random, stored as a hash. The
`SessionStart` hook injects into the session's context the line telling the
agent to pass it to `worker_open`, and writes it to `CLAUDE_ENV_FILE` so the
CLI in the session's shell joins too (`mycelium worker open` reads
`MYCELIUM_SESSION_KEY`). `worker_open(join_key=...)` binds the new worker to
the session.

This is a capability, not a declaration. A sibling session on the same
credential cannot name another's session, because it was never given its key;
another member of the workspace holding a leaked key joins nothing, because
the key must come from the person who opened the session. The worker stays
bound to the credential that opened it, so nothing in ADR-0072 moves: the join
adds membership, never authority, and a test takes a task under the agent's
worker with the hooks' credential and is refused. A key that is unknown, or
whose session closed, is refused with its own code and no worker is opened,
so the agent learns its context is stale instead of silently working
unjoined; the CLI in the shell opens its worker unjoined and says so.

**The key survives a reopening.** The hooks keep the key in their state file
and present it whenever they open the session again; the server keeps a key
that matches its hash and issues a new one otherwise. Measured end to end on
2026-11-26, before this: a session the server had closed was reopened by its
next hook with a new key, and the agent's `worker_open` was refused. The same
run found the second way to lose it: the reconcile a `SessionStart` launches
runs before the new session is in the host's registry, and the hooks dropped
the state file of every session the registry did not list. They now drop only
the files of sessions the server closed, and the server applies the grace.

### 3. Attention is reported by the host, on transitions, and the server reads it as a claim with a date

| hook | attention |
|---|---|
| `SessionStart` | open (or reopen) the session, `your_turn` |
| `UserPromptSubmit`, `PostToolUse` | `working` |
| `Notification: permission_prompt` | `blocked`, on `permission` |
| `Notification: elicitation_dialog` | `blocked`, on `question` |
| `Stop`, `StopFailure` | `your_turn`, and a reconcile of the machine |
| `SessionEnd` | close |

Every hook runs one command, `mycelium-hook`, which reads the payload on
stdin. `SessionStart` is synchronous, because it injects the key and an async
hook cannot; `SessionEnd` is synchronous, because the process is exiting;
every other hook is `async` and makes nobody wait. The hook never fails the
session it observes: every error goes to a log in the state directory and the
exit code is 0, because an observer that can break what it observes is worse
than none. (Since ADR-0119 one hook on `Stop` is synchronous too; which
hooks the session waits for is ADR-0134's decision 4, once that is accepted.)

The hook is cheap when there is nothing to say. Measured 2026-11-26: the full
CLI takes 0.7 to 0.9 s to start (importing the HTTP client alone takes most of
it), a bare interpreter 0.1 s. The hook decides with the standard library and
the state file whether the state changed, which costs 150 to 170 ms for the
`PostToolUse` that fires on every tool call; only a transition loads the
client and calls the server, 0.5 to 0.9 s in an async hook.

Only the credential that opened a session may report on it or close it, the
same predicate shape as `belongs_to`; since the amendment of 2026-12-08 the
person who opened it may also close it, through its inbox. Any member may read it. A repeated state
keeps the time it was entered, so "working for 40 min" is not reset by every
tool call.

**Waiting and dead look the same from the server, so the machine says which.**
A session that waits for its person sends nothing, and neither does one whose
terminal was killed; there is no periodic hook (checked against the hooks
reference on 2026-11-26), and `SessionEnd` is not documented to fire on a
killed terminal. `sessions.reconcile` takes the list of sessions the host has
alive on a machine and closes, as `gone`, the open sessions this credential
opened on that machine that are not on it, and confirms the rest. It is run by
the hooks at most once a minute per machine, on `Stop` and, detached, on
`SessionStart`, and by every `mycelium sessions`. A session heard from in the
last two minutes is never closed by it: the host reads its list before the
call arrives, and a session opened in between is alive and unlisted. The
margin is on the server's clock, so a host whose clock is off cannot close
what it should not.

The server derives one more thing about a session, and one about each task
it holds (amendment of 2026-12-13). A `working` session not heard from in 15
minutes is shown as gone quiet; a waiting one never is, because its silence
is the expected kind. The idle sweep closes a session silent for three days
with no open worker, for the machine that never comes back to reconcile.

### 4. The CLI view is local first

`mycelium sessions` reads three sources, in this order of authority:

1. `claude agents --json`: which sessions are alive on this machine and their
   live status, including `waiting` with what for. Its tmux pane is found by
   walking each pid up to a `pane_pid` through `ps`, which answers the same
   columns on Linux and macOS.
2. The hooks' state files: which Mycelium session each host session opened.
3. `GET /sessions`: the tasks each session's agent holds, and the sessions on
   other machines.

Before reading the page it corrects the server for this machine: a live
session the hooks never opened (hooks installed after it started) is opened,
a state that differs from the registry's is sent, the machine is reconciled.
The registry is the fresher source, and this is what clears the stale
`working` an interrupt leaves (`Stop` does not fire on one). The page is then
drawn in the server's order and groups, the same as the web: **Needs you**,
**Working**, **Gone quiet**. A session on another machine is in its group like
any other, with the machine where a local one shows its tmux window; a group
per machine would put "which one needs me" second.

`--pick` is for `tmux display-popup -E`: each row carries a key, and the key
switches the client to that session's pane. `--watch N` redraws every N
seconds, for a pane kept open beside the work. `--json` prints the rows with
their tmux target. An unknown shape from `claude agents --json` is an error
naming the command, never an empty list; without the server, the view shows
this machine from the registry alone and says so.

`mycelium session install-hooks` prints the settings block and the tmux
binding; with `--apply` it merges the hooks into `~/.claude/settings.json`,
adds them only to events that do not run them yet, leaves every other hook as
it was, and keeps a copy of the previous file.

### 5. The web has a sessions page, not a panel of rows

A `/sessions` route in the navigation, and a count of sessions that need the
person in the app shell, visible from every page.

- The page reads top to bottom as the questions are asked: **Needs you**
  (blocked first, then your turn, each with how long it has waited), then
  **Working**, then **Gone quiet**, collapsed.
- A row leads with the project and the task it holds (linked), then the state
  in words ("waiting for a permission for 12 min", "finished, waiting for your
  next instruction"), then machine and title in a quieter line. No uuid is
  ever shown; a session without a project shows its machine and title.
- The tasks board keeps one line, "3 sessions, 1 needs you", linking to the
  page, in place of the collapsed panel.
- Workers opened outside any session (another MCP client) appear as sessions
  of agent `unknown` with no attention, so the page stays complete rather
  than tidy.
- The page refreshes every 15 seconds while visible and on focus. A push
  channel does not exist in the app (no SSE endpoint), and adding one for a
  page that a 15-second poll serves is not justified yet.

### 6. One operation registry

`sessions.open`, `sessions.report`, `sessions.reconcile`, `sessions.close`
and `sessions.list` are declared once on the operation registry of ADR-0068,
as task pins were: new operations arrive on the registry rather than beside
it. The four writes are REST-only, declared so with their reason: they are
made by the host, which sees the session's prompts, never by the model inside
it, whose word on whether it is blocked is not one to show a person as fact.
The read is on both surfaces (`sessions_list` over MCP), so an agent can see
who else is working and on what. The order and the groups are computed once,
in the service, so the CLI and the web cannot disagree about who comes first.

The worker operations stay where they are, written by hand on both surfaces,
and this record does not move them. Measured while starting phase A: the two
surfaces answer a worker with different keys (`id` over REST, `worker_id`
over MCP), and the REST close takes the worker in its path, which the
registry's body binding refuses. Moving them means changing what released
CLIs and running agents already read, for a change that only adds one
argument. `join_key` is added to the route and to the tool, and a test
asserts that both surfaces accept it and answer the session id, so the pair
that nothing held together is held on the part this record touches.

## Phases

- **A.** Table, migration, service, the session operations on the
  registry, `join_key` on the worker route and tool with the test that holds
  the two together, the idle sweep, tests against Postgres.
- **B.** CLI: `mycelium-hook` (the one entry point every hook calls),
  `mycelium sessions` with `--pick`, `--watch` and `--json`,
  `mycelium session install-hooks` with `--apply`.
- **C.** Web: the route, the shell count, the board line, i18n in it and en,
  the browser suite selecting by role.

## Alternatives rejected

- **Make the CLI token an assistant token so both credentials share the
  worker.** It would make the hook-side and the agent one principal by
  identity, which is exactly the limit ADR-0072 states as a cost (one model,
  two workers, each able to name the other's). It widens a hole to avoid a
  table.
- **Group workers by a session id the client declares.** Free and automatic,
  and the reason ADR-0063 minted ids: a declared string is one any sibling
  can repeat. The join key is server-minted and given to one session only.
- **Keep liveness local and leave the server out (the first candidate of
  this analysis).** It holds for the CLI and fails the stated need: the web
  is where Angelo looks when he is not at that machine, and the server is the
  only place that sees every machine. What stays local is the detection;
  what is published is a claim with a date.
- **Scrape tmux panes, or adopt a tool that does (claude-squad, recon,
  claude-tmux).** Scraping breaks on any change of the TUI's text, cannot
  tell silent thinking from idle, and sees one machine. The host's own
  registry and hooks are structured and documented.
- **A heartbeat from Claude Code's status line.** `statusLine.refreshInterval`
  is the only timer the host offers, and it would tell waiting from dead
  directly. It replaces the person's own status line, which is theirs to
  configure, and it runs a command per session every few seconds to learn what
  one reconcile per minute per machine already says.
- **Adopt a tool that owns the sessions (agent view, vibe-kanban,
  agent-deck).** They require every session to be born under them, and none
  knows what task a session is on.

## What this does not cover

- **Steering from the web.** Sending an instruction to a session from the
  page needs a delivery path into a running local process. ADR-0067 already
  stores an instruction as a comment assigned to an agent; delivering it is a
  local relay this record does not design. It is the next record, and the
  page is built so that the action has a place on the row.
- **Interrupts.** `Stop` does not fire on a user interrupt, so a session
  interrupted and left alone stays `working` on the server until the next
  prompt, or until a `mycelium sessions` on that machine corrects it. The web
  says "since" next to every state for this reason.
- **How long a session already open has waited.** A session that was running
  before the hooks were installed is opened by the first `mycelium sessions`,
  and its state is dated from then: the host's registry says what a session is
  doing, not since when.
- **A machine where nothing runs.** If every session on a machine waits and
  none ends a turn, nothing reconciles it; a terminal killed there stays on the
  page as waiting until something runs on that machine, or for three days.
- **Hosts other than Claude Code.** The table names the host; only the
  Claude Code hooks are written.
- **The key in the transcript.** The join key enters the session's context,
  so it is in the transcript on disk and in what the host sends to its model
  provider. What it grants is membership of a worker in one session's row,
  never an action; a leaked key lets its holder put a worker of its own
  under that row until the session closes.
- **A dishonest host.** Attention is a claim by the credential that opened
  the session. It is shown as one, never used to decide anything.

## Amendment (2026-12-08, task 7150f74f): the person who opened a session closes it, and the row says what its last turn did

§3 said that only the credential that opened a session may report on it or
close it. A person on the page could not end a session at all, and the row
said "no task taken" for a session that had just delivered one: moving a
task into a checking station gives its lease back, so the session held
nothing, which was true and useless (measured by Angelo on 2026-12-08).

**Decision.**

- **A session is closed by the credential that opened it, or by the person
  who opened it, through its inbox.** The person's close is a message of
  kind `close` carried out by the session's relay, as ADR-0079's amendment
  of the same day decides; the server closes the session when the relay
  says its process is gone, and then also closes its workers and frees what
  they held. Reporting on a session stays with the opening credential
  alone. The page asks for a confirmation before it sends the close.
- **The row lists the tasks the session touched in its last turn, with
  their state now**, whether or not it still holds them, before the tasks
  it holds and did not touch. A task is touched when a worker of the
  session (closed ones included) moved it, took or gave back its lease,
  recorded a verification on it or raised an escalation on it since the
  turn began (`task_moves`, `task_leases`, `task_verifications` and
  `task_escalations` by `worker_id`, joined to `agent_workers.session_id`;
  `touched_in_turn` in `services/agent_sessions.py`). Three are listed, a
  task waiting for a person's decision first, then the one furthest along
  its workflow, then the most recent; the rest are counted. The revisions
  and activity entries a worker wrote are not read yet: they join the same
  union, as one more branch, when the attribution of writes to workers
  lands.
- **A fourth group, `seen`**, between working and gone quiet: a finished
  session whose last answer the reading person marked seen. The order and
  the groups stay computed once, in the service, for the CLI and the page.

**Consequences.**

- A session that delivered a task to a checking station shows that task in
  its checking state, after its lease is gone.
- Closing from the page ends the session on its machine and takes the row
  out of every active group, with the leases its agents held.

**Limits.**

- A task touched only by an edit of its text or a comment is not listed
  until the attribution of writes to workers is read here.
- A worker that joined no session touches nothing on any row.

## Amendment (2026-12-13, task 1d684424): a hold with no write of its holder is shown as stale

A session that reports is not a session that works on what it holds. Gone
quiet (§3) reads the session's own signals, so a session that keeps
reporting `working`, or keeps renewing its lease, and writes nothing on the
task it holds looked busy on the row while it kept that task from every
other session. Nothing read the writes on the task itself.

**Decision.**

- **A held task is stale when its possession is live and its holder has
  written nothing on it for more than thirty minutes.** A write is a
  revision or an activity entry attributed to the holding worker on that
  task (ADR-0115), a comment included; a write by another worker on the
  same credential does not count, and neither does renewing the lease. The
  idle time runs from the holder's last write on the task, or from the
  taking of the lease when it wrote nothing since.
- **Derived on read, with no column** (`held_tasks` in
  `services/agent_sessions.py`, `STALE_HOLD_AFTER`), and returned with each
  held task (`idle_since`, `stale`) and as the page's
  `stale_hold_after_seconds`, so every surface reads one rule.
- **The row says it next to the task**, wherever the task is listed (held
  or touched this turn): "nothing written on it for 42 min".
- **Thirty minutes**, the value proposed and accepted on the task: twice
  the gone-quiet limit, because a write on a task records a step after it
  ends (a test run, a build), so the margin covers a whole step and not one
  tool call.

**Consequences.**

- A session that holds a task and does nothing on it is visible as such,
  whatever it reports.
- The home page reads the same field rather than a second implementation
  (task dae41bb8).

**Limits.**

- A holder that works on a task while writing only elsewhere (a note, a
  commit, memory) reads as stale on that task.
- The mark is information on the row, not an action: nothing releases or
  preempts a stale hold.

## Amendment (2026-12-17, task c0010da1): a session host is a contract with declared capabilities, not Claude Code alone

The original record held one host (`CLAUDE_CODE = "claude_code"`) as a
module constant in `cli/src/mycelium_cli/agent_host.py`, restricted
`agent_sessions.agent` to `'claude_code'` with a database check constraint
(`ck_agent_sessions_agent`, migration 0038), and parsed only Claude Code's hook
payload schema in `session_hook.py`. Running Codex, Gemini CLI, or Antigravity
(`agy`) beside Claude Code left those sessions invisible on the sessions page
or reduced them to `unknown` orphan workers with no attention state.

Two needs must stay separate: observing a session a person opens in a terminal
(owned by the harness process, observed through its native hooks) and driving a
session the hub starts (where Agent Client Protocol applies for Codex, Gemini
CLI, and `agy`, and the unmodified `claude` binary on the person's machine
applies for Claude Code).

**Decision.**

- **Host contract and presence discovery.** `cli/src/mycelium_cli/agent_host.py`
  defines the `AgentHostAdapter` protocol and structured `HostCapabilities`
  (`live_registry`, `lifecycle_events`, `context_injection`, `wake`,
  `usage_export`, `hub_session_id`). Built-in adapters live as independent
  modules under `cli/src/mycelium_cli/hosts/` (`claude_code`, `codex`,
  `gemini_cli`, `agy`) and external adapters may register under the
  `mycelium_cli.agent_hosts` entry-point group. `discover_hosts` scans by
  presence and isolates every import or contract error so one broken adapter
  never stops the others.
- **One hook entry point, mapped by state.** `mycelium-hook --host <h>`
  (defaulting to `claude_code` for existing settings files) delegates payload
  parsing and `SessionStart` context formatting to the chosen adapter, stays
  standard-library-only on the fast path, and exits 0 on every fault, an
  adapter's own `SystemExit` included, so it never breaks the observed session.
  It loads only the adapter of the host it was asked for: a fault or a slow
  import in one adapter does not reach the sessions of another. Permission and
  turn-end events are mapped to Mycelium states (`working`,
  `blocked:permission`, `blocked:question`, `your_turn`, `close`) rather than
  assumed to share event names: `PermissionRequest` and `Interrupt` on Codex,
  which has no `Notification`, `StopFailure` or `PostToolUseFailure` (rev.
  c618b10), so a question asked in a Codex session and a failed turn are not
  told apart; `BeforeAgent`/`AfterTool`/`Notification`/`AfterAgent` on Gemini
  CLI; strict protojson camelCase `SessionStart`/`PreInvocation`/
  `PostToolUse`/`Stop` on `agy`, where a subagent is told by
  `rootConversationId` and a turn's end by `fullyIdle`.
- **What `agy` leaves to be inferred.** It repeats `PreInvocation` with the same
  `lastUserInput` when a subagent returns, so a repeated prompt is dropped until
  the turn ends and is a new prompt after. The reply is read in a bounded tail
  of the transcript, back to the turn's `USER_INPUT`: a turn that ended in an
  error or was cancelled with no text has none.
- **Each host's hooks file in its own shape.** The adapter holds the one table
  of its events, the key they sit under (`hooks`; on `agy` the name of the hook,
  `mycelium`, beside the person's own) and its unit of time (milliseconds on
  Gemini CLI, seconds elsewhere). Events at the top level made `agy` skip the
  whole file, and seconds written for Gemini CLI would have killed every hook
  after 5 to 30 ms; both were found by verification on 2026-12-19.
- **Schema and surface parity (migration 0103).** `SessionAgent` and
  `ck_agent_sessions_agent` widen to the closed set
  `('claude_code', 'codex', 'gemini_cli', 'agy')` (an earlier note misread
  `models/agent_session.py:140` as an unconstrained string; line 98 carried the
  check constraint, so migration 0103 is required and applied). `agent_sessions`
  gains a nullable `model` column. `sessions.list` (REST and MCP),
  `workers_list` (REST and MCP), the web sessions page, and `mycelium sessions`
  all surface host, model, and declared missing capabilities (for example,
  `wake unavailable` / `sveglia non disponibile`) from one core rule. (Since
  2026-12-22, task 693520a9, the enum and the server's own table of
  capabilities are gone: migration 0120 replaces the list with the form of a
  key, and the capabilities are the ones the adapter sends when it opens the
  session. Only their names stay a closed set, and a test holds that set
  equal in the CLI and the core.)
- **Piloting boundary and packaging guard.** Hub-started session piloting via
  ACP (`agent-client-protocol`) is deferred until the first consumer exists.
  `claude-agent-sdk` and the proprietary `claude` binary never enter Mycelium's
  images or manifests, enforced by an automated test.

**Consequences.**

- Sessions from `claude_code`, `codex`, `gemini_cli`, and `agy` appear together
  on the sessions page and in `workers_list` with honest capability gaps.
- Adding another harness means adding one adapter module, without rewriting
  hook routing or UI logic and, since 2026-12-22 (task 693520a9), without a
  migration or a release of the server. Until then it also widened a closed
  enum.

**Alternatives rejected.**

- **Third-party Python hook-normaliser packages (`agentseam`, `openhook`,
  `agenthooksprotocol`).** Early alpha or async, missing permission waits,
  `StopFailure`, and `agy`'s strict protojson `injectSteps`/`fullyIdle`
  semantics, and incompatible with the synchronous stdlib-only fast path.
- **Bundling `claude-agent-sdk` or `claude-agent-acp` for Claude piloting.**
  Bundles the proprietary Claude Code binary (139–149 MB) under commercial
  terms and ties execution to API keys rather than the user's own `claude`
  subscription binary.

**Limits.**

- Hosts without a live process registry (`codex`, `gemini_cli`, `agy`) cannot
  be reconciled against killed terminals; `agy` also emits no `SessionEnd` or
  permission `Notification`, so a killed `agy` terminal relies on the server's
  gone-quiet and idle-sweep windows.
- `agy 1.5.32`'s ACP stdio server (`agy acp --stdio`, measured live on
  2026-12-17) supports ACP v1 `initialize`, `session/new`, `session/list`,
  `session/load`, and `session/resume`, and refuses unstable v2 `quota/status`
  with `-32601 Method not found`.

## Amendment (2026-12-25, task b4009abd, proposed): this record observes, and delivering has its own

[ADR-0134](0134-delivering-is-not-observing.md) is the record. It is proposed, and
until it is accepted and built this one describes what runs. What it changes
here:

- "The hook never fails the session it observes" stays true of observing. So does
  "makes nobody wait", between the two ends of a session: at its start and at its
  close the session waits for the hook and for the hub, as this record has it. A
  hook that delivers is waited for, and may refuse a call or the end of a turn.
- "Only `SessionStart` and `SessionEnd` are synchronous" gives way to a table of
  what the session waits for at each event. It was already untrue:
  `mycelium-hook --boundary` (ADR-0119) runs on `Stop` synchronously and can keep
  the turn going.
- The one entry point of the amendment of 2026-12-17 stays. The host contract
  gains the events around a tool call and three outputs, and moves to a package
  of its own.
- `SessionStart` is not always the session's. Claude Code runs it again when a
  subagent compacts, with the subagent's `agent_id` in the payload, and the hook
  of this record answers with the parent session's start text: 52 of 55
  compactions of subagents on one machine, 24 and 25 December 2026. That is a
  defect of the code today, whatever becomes of ADR-0134, and task 9f8c986d
  corrects it.
