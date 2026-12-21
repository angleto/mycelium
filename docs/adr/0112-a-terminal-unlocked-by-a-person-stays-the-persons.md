# ADR-0112: A terminal unlocked by a person stays the person's, and the boundary against a model is the machine

Status: Accepted (2026-12-12, Angelo, task 6568cd4d). Proposed 2026-12-08.
Relates to: ADR-0084 (the person at the terminal), ADR-0066 and its
amendment of 2026-12-08, rewritten 2026-12-09 (no MCP caller is the
person; stdio calls with an agent token),
ADR-0072 (the caller classes), migration 0077 (`person_confirmations`, the
confirmation in the web app of an act a model proposed).

The amendment of ADR-0066 of 2026-12-08 made the MCP stdio transport a model:
a person's session token was there an argument a model passed on every call
(since 2026-12-09 stdio takes an agent token instead, read from its
environment, and the person's token never reaches the model through it).
Since an MCP caller may still be the person asking through a model, an act
reserved to a person is, on MCP, proposed and then confirmed by the person in
the web app. Task 6568cd4d asked the same of a terminal unlocked with
`mycelium auth unlock`. This record measures the three ways proposed, and
keeps the terminal the person's.

## Context

ADR-0084 already keeps a person's session apart from the processes a model
runs. The CLI uses the unlocked session only when the command has a
controlling terminal, its session id is the one stored at unlock, and its
parent is the shell that unlocked; every other process uses the agent token,
which is an agent to every guard. So the question is not whether a model's
commands are the person's by default (they are not), but what a model can do
to get past the three checks, and what each option costs the person.

Measured on 2.6 at 8d8d3452, on the Debian machine that runs the test
database (Linux 6.12):

| what | measured |
|---|---|
| a Claude Code agent's Bash shell | `/dev/tty` fails, "no such device or address"; the shell leads its own session with no terminal (`ps -o tty` prints `?`) |
| `mycelium auth status` from that shell | "acting as: the agent token" |
| a pty made by the agent (`script -qec ... /dev/null`) | a terminal (`/dev/pts/38`), but a new session id (2997013, the shell's is 2997011) and parent `script`: the CLI uses the agent token |
| `kernel.yama.ptrace_scope` | `0`: a process of the same user may trace any other, the unlocked shell included, and `gdb` is installed |
| `dev.tty.legacy_tiocsti` | `0`: typing into another terminal with `TIOCSTI` is off |
| tmux | the server's socket is the user's, so any process of the user can `send-keys` into an unlocked pane |
| the session file | `~/.config/mycelium/terminal`, mode 0600, readable by every process of the user |
| what the person does from an unlocked terminal | the person's timer (`timer start`, `stop`, `pause`, `resume`, `entry edit`, `entry rm`), `task decide`, `revoke-decision`, `resolve`, `budget`, `workflow threshold` |

So a model that is not pretending, the case that happens, is already the
agent at the terminal. A model that sets out to pretend has three ways in,
all as the same OS user: read the session file and call the API, trace the
unlocked shell and fork a command under it, or type into its pane. ADR-0084
names the first and the third. The second is inferred from the setting and
the tool being there, not carried out: no shell was traced for this record.

## Options

### 1. The process declares that it is at a terminal

A header or a flag the CLI sends when it sees a TTY. Refuted by ADR-0084's
own rejection: the server cannot check a header and any caller can send it.
What exists instead is stronger than a declaration, the three checks, made
by the CLI on facts the kernel gives it. Against a pretending model they
fail as measured above: with `ptrace_scope` 0 a command forked inside the
unlocked shell has its terminal, its session and its parent. A TTY can be
faked, then, by whoever can trace the shell or type into it; it cannot be
faked by a pty of the model's own.

### 2. The terminal is always mediated, and a person's act is confirmed out of band

The unlocked session would be a model's (`human_stdio`-like), and each act
reserved to a person would wait for a confirmation through a channel the
model does not write, as MCP now does: the CLI would get a link back, and the
person would confirm in the web app (`person_confirmations`). The mechanism
exists; what this option decides is whether the terminal uses it.

- It classifies wrongly the case that happens. The person typing in the
  pane is the person; under this option every one of their commands is a
  model's, and every person's act asks for a second step.
- Friction, counted on what the person does from the terminal: each timer
  start, stop, pause and resume, each correction of an entry, each decision,
  revocation, resolution, budget and threshold. ADR-0083 made the timer the
  person's, and the terminal is where it is driven without a browser.
  ADR-0084 rejected the two forms of this already ("a second factor on each
  act", "confirming CLI acts in the web").
- What it defeats: the pretending model, on every path above, as long as the
  confirmation channel is one the model cannot read or write. On a machine
  where the model is the same OS user, a confirmation shown in a terminal or
  read from a file is not that channel; a phone is.
- What breaks today: nothing is removed, but `task decide`, `resolve`,
  `budget` and the person's timer stop completing in one command.

### 3. Separate credentials

The person's session and the agent's token are different credentials, held
apart. This is what ADR-0084 built: the agent token, and a session per
unlocked shell, bounded by the server to 12 hours and revoked by `mycelium
auth lock`. What refutes it as complete is the same OS user: every file the
person can read the model can read, and every process the person runs the
model can trace. Separate credentials hold against a pretending model only
when the OS keeps the model from the person's: a sandbox that denies the
read of `~/.config/mycelium/` and `ptrace`, the tmux socket out of its
reach, or the model running as another user.

## Decision

Keep ADR-0084 as it is, options 1 and 3 together as they already are, and
do not make the unlocked terminal mediated. The web app's session and the
unlocked terminal's are the person: the person logged in, and what they
type or click reaches the service with no second confirmation. Name the
machine as the defence against a model that sets out to pretend, and set it
where agents run:

the agent's harness denies reads of `~/.config/mycelium/terminal` (for
Claude Code, a deny rule in the user's settings). It is not a change to
this repository; it is the machine's.

`kernel.yama.ptrace_scope` at 1 was considered and not set: it would stop a
model tracing the unlocked shell, and it would also stop the person
attaching a debugger to a running process without `sudo`. Tracing a shell
to run commands under it is a deliberate attack, of the class of reading
the browser's token from its storage, and Angelo accepted that class as a
risk on 2026-12-12 rather than pay for it in daily work. The shortcut a
model takes in practice is reading the file, and the deny rule stops it.

**A passkey for every reserved act was tried and withdrawn.** Between
2026-12-11 and 2026-12-12 every act reserved to a person, from the web app
and the terminal alike, waited for the person's passkey, act by act
(migrations 0086 and 0087, never released). Four verifications attacked it
and each found another door: the cost was a confirmation on every close,
every decision and every naming of a verifier, in the web app too, where
the person had just logged in. Angelo withdrew it on 2026-12-12: a session
the person opened is the person, and the case it defended against, a model
reading the person's files on purpose, is the machine's to stop. The
measurement that decided it is the one above: from an agent's shell the CLI
already acts as the agent token, and a model reaches the person's session
only by reading the file it is denied, or by tracing the shell on purpose.

## Why not option 2 for the terminal, when stdio became a model

On stdio a model chooses every call, always: no call on that transport is
typed by the person. At an unlocked terminal the person types every call
the CLI makes with the session, unless a model has worked against the OS to
get there. Classifying by the case that happens puts stdio among the models
and the terminal with the person; the attacks that remain are an OS user's,
and their remedy is the OS's.

## What this does not cover

- **macOS.** The measurements are Linux's. Whether a process of the same
  user can trace a shell there, under the platform's own protections, is
  not measured here.
- **The person asking a model to act for them** ("resolve this escalation"
  written to Claude Code). Over MCP that is a proposal the person confirms
  in the app with a click. Through the CLI it is the agent token, a model's
  call, refused; the CLI has no proposal command, and adding one is not
  decided here. The agent timer is an agent's own (ADR-0083).
- **A model that reads the session file where the harness does not deny
  it.** It acts as the person: closes its own work unchecked, resolves its
  own escalation, confirms its own proposal. The verifications of task
  6568cd4d did exactly this, and it is the limit this record accepts.
- **The deny rule matches what a command says, not what it does.** It
  stops the Read tool and any shell command naming the path; a command
  that builds the path from pieces gets past it. The harness's sandbox,
  which confines what a process opens whatever it names, would close that,
  and is off on the machines measured.
- **Windows**, where the CLI finds no controlling terminal and is always the
  agent.

## Amendment (2026-12-14, task bbc79ac7): the content of a waiting task

ADR-0104's amendment of this date holds a waiting task's content against a
model's writes (migration 0093). The person resolves a `scope` or `spec`
escalation by editing the task, and this record's decision applies to it
unchanged: from the web app or an unlocked terminal the person's edit
passes with no second step. Task bbc79ac7 was specified on 12 December,
before the passkey was withdrawn, and asked for a step-up on that edit;
the withdrawal above is why there is none.
