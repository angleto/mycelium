# ADR-0079: A person writes to a session through its own inbox, and the page says whether it arrived

Status: Accepted (2026-11-27, Angelo approved it with the 30-day retention;
revised the same day on his instructions that the server stay host-neutral
and that nothing be overbuilt, and after an adversarial review)
Relates to: ADR-0078 (the session entity, its hooks and its page, which left
this record to be written), ADR-0067 (an instruction is a comment assigned to
an agent), ADR-0072 (the caller classes, and which acts are a person's),
ADR-0068 (one operation registry).

This record decides how a person sends an instruction from the sessions page
to one of their agent sessions running on a machine, and how the page tells
them whether it arrived. It records what was measured on 2.4.28 and Claude
Code 2.1.332, the decision (a host-neutral message record on the server; per
host, a relay that polls it; for Claude Code, a relay per session started by
its hooks, writing into the session's documented inbox socket), the delivery
states, who may send and who may read, the phases, the alternatives
rejected, and what the design does not cover. Its amendment of 2026-12-08
keeps each session's last prompt and answer on its row, and lets the person
close the session through the same inbox. Its amendment of 2026-12-17 adds a
`wake` message with no text, enqueued only by the server, never to a session
waiting for its person or one the person is using. Its amendment of
2026-12-25 says what became of a close, after the row it was asked from has
gone.

## Context

ADR-0078 made the page answer "which session needs me". It does not let the
person answer: to reply they still go to the machine, find the tmux window,
and type. Angelo's need, stated on 2026-11-26, was both halves: follow the
sessions and give them input. Mycelium must not be tied to one agent host or
model provider (Angelo, 2026-11-27): other LLMs are to be integrated.

Measured on 2026-11-27, on Angelo's machine:

| what | measured |
|---|---|
| live Claude Code sessions (`claude agents --json`) | 10 |
| inbox sockets under `/run/user/1000/cc-socks/` | 10, one per session |
| of the 10, sessions launched with `--channels` | 0 |
| variables in a session's Bash | `CLAUDE_CODE_MESSAGING_SOCKET`, `CLAUDE_CODE_MESSAGING_TOKEN`, `CLAUDE_CODE_SESSION_ID`, `TMUX_PANE` |
| a line written to a session's own socket from its Bash, after the auth line | delivered between two tool calls of a busy turn, shown to the model as a message from another session, not as the person's words |
| what the socket answers | nothing, on success too (connection closed with no bytes) |
| push channel from the server to a client | none (no SSE or WebSocket route) |
| writes made by any authenticated call with an agent token | one: `UPDATE agent_tokens SET last_used_at = now()` in the token resolution (`core/migrations/versions/0012_agent_token_workspace_binding.py`) |
| `kernel.yama.ptrace_scope` | 0: any process of the user may attach to any other |
| transcripts under `~/.claude/projects` | mode 600, owned by the user: readable by every process the user runs |

What Claude Code documents, read on 2026-11-27
(`code.claude.com/docs/en/cross-session-messaging`, `/channels`,
`/channels-reference`, `/hooks`, `/remote-control`, `/agent-view`):

- **The inbox socket** is bound by every session from 2.1.224 (macOS, Linux,
  WSL 2), with no launch flag; its path and a per-session token are exported
  to hooks and Bash before any hook runs. "A script or hook to post into a
  session" is a stated use; such a process proves it is the session's own
  child with `{"type":"auth","token":"..."}` as its first line. An idle
  session starts a turn; a busy one reads the message between tool calls. A
  message is plain text, about a million characters at most, and it "can't
  approve anything": permission prompts still fire. The frame after the auth
  line is not on the public page; the binary's own debug line prints it as
  `{"type":"user","message":{"role":"user","content":"..."}}`, which is what
  the measurement used.
- **Channels** (research preview) push events into a session and can relay
  permission prompts, but only into a session launched with `--channels`, and
  a server outside the allowlisted marketplace also needs
  `--dangerously-load-development-channels`.
- **Hooks** cannot wake an idle session: their output waits for the next
  turn.
- **Remote Control** joins a session to claude.ai, with no API for a third
  party. `claude agents` sends only from its own interactive panel.

## Decision

### 1. A session message is its own record, written by a person to their own session

`agent_session_messages` is a new org-scoped, RLS-protected table: the
session it is for, the person who wrote it, the text (at most 8 000
characters), and its state with the time it was entered.

It is not an ADR-0067 instruction. That one is a comment anchored on a
document, closed by the person when the work it asked for is done. This one
has no document, and its lifecycle is delivery, not completion.

**Only a person sends, and only to an open session they opened.** The send
requires `caller.is_person`, so every other class is refused: an agent
token, the CLI's included (it sits in a file every process of the user can
read), a capability, a dispatched run, a message turned into calls by a
model, a system caller. The reason is what a message reaches: a session with
local tools, and in auto mode one that acts without asking. If an agent
could send, an agent misled by what it read in one project could drive the
person's sessions in every other project. A session someone else opened, or
one already closed, is answered as absent, never as forbidden.

**Only the person who wrote a message reads it.** The sessions list is read
by every member and, over MCP, by their agents (ADR-0078 §6); a message may
hold anything the person types, personal data included. Messages are
therefore never in `sessions.list` (the amendment of 2026-12-08 puts the
session's last exchange there, and only that). A separate read, REST only and person
only, returns the caller's own messages to their open sessions. Each list row
gains `can_send`, true when the caller is a person, opened the session, and
the session accepts messages (§3), so the page shows a composer exactly where
a send will succeed.

### 2. The Claude Code relay belongs to its session

This section describes the one relay written now; §6 says what of it is the
server's and what is the host's.

`SessionStart` launches `mycelium-hook --relay` detached, as it already
launches the reconcile. The relay inherits the socket path, the token and
`CLAUDE_PID`, the Claude Code process the hook is a child of (all three
measured in a hook's environment, phase B), and keeps them in memory; they
never reach the server or a file. One relay per Claude Code process, not one
per machine, because the token is per process and exists only in that
process's children; a machine daemon would have to gather every session's
token in one place.

One relay per process and not per session, because `/clear` and `/resume`
give the process a new session id and fire `SessionStart` again in it: a
relay per session would leave one more behind at each. The relay takes an
exclusive `flock` on a lock file named after the process, and a second relay
for the same process exits at once; the lock goes with the process, so a
crashed relay never leaves it held. Before starting a relay, `SessionStart`
writes which host session the process is in now, and the relay reads it at
every poll, so after a `/clear` the running relay serves the new session.
The relay exits at the first poll that finds `CLAUDE_PID` gone: a relay is
detached from the terminal, so without this an orphan of a killed session
would keep polling. A dead process's pid is not taken again within one
poll: on the machine of the measurement pids advanced by about a hundred a
second against a `pid_max` of 4 194 304, so a pid returns after hours.

### 3. Delivery: poll, claim, write, report, at most once

1. Every 5 seconds the relay calls `POST /sessions/messages/claim`
   with the credential that opened the session (the same predicate as
   `report`). The server answers with no message, or with the oldest
   `queued` one, which it moves to `claimed` under the session's row lock.
2. The relay writes the auth line and one frame to the socket. The text
   begins with a line the server composed and returned with the message,
   naming the person and the message ("Message from Angelo, sent from the
   Mycelium sessions page, message 3f2a"), so the receiving model knows where
   it came from and every relay says it the same way.
3. The relay reports `delivered`, or `failed` with the socket error, to
   `POST /sessions/messages/outcome`. The outcome is accepted
   only from `claimed`, and only the first one counts; a repeat answers the
   stored state.

`delivered` means written to the socket without an error, and no more: the
socket answers nothing on success either, so a write Claude Code accepted
and dropped looks the same. The evidence that the session received it is the
row's attention moving to working, which the page shows beside it.

**States.** Five are stored: `queued`, `claimed`, `delivered`, `failed`, and
`not_delivered`, which every path that closes a session (`close_session`,
`reconcile`, `close_idle`) sets on its `queued` messages in the same
transaction. It is stored, not read off the closed session, because a closed
session can be reopened (a resume, ADR-0080), and its new relay must not
deliver, days later, an instruction the page had shown as not delivered. A
`claimed` message is left as it is: its relay may already have written it,
and the outcome it reports, accepted even after the close, says so; without
one it reads as uncertain.
One state is read off the stored ones: `claimed` for more than two minutes
is shown as **uncertain**. Nothing is sent again on its own: an instruction
carried out twice ("rebase and push", "delete the branch") cannot be undone,
and one not carried out is visible on the page and costs one click.
Resending creates a new message.

**Polled every five seconds, not pushed.** Ten sessions on a machine make two
requests a second, each an indexed read, and a message waits five seconds at
most. Each authenticated call also touches its token's `last_used_at`, and
ten relays share the CLI's token: two updates a second on one row, for a
timestamp read at minute resolution. Phase A corrects that at its origin, in
the token resolution: the column is written only when it is a minute old. A
push (a long-poll woken by `LISTEN`) would cut the requests and the wait at
the cost of a listener connection per API process and waits that must not
hold a pooled connection (15 per process); worth building when the request
rate is measured to matter, not before.

**Whether a session accepts messages is said by its host, once.** The hooks
open the session with `accepts_messages` when the machine runs relays (§5).
A relay that died while its session lives leaves its messages `queued`, and
the page says so ("waiting to be delivered"); no heartbeat is kept for it.
A claim that answers 404 (a live session the idle sweep closed after three
silent days) is not an exit: the relay keeps polling, and the session's next
hook reopens it.

### 4. The page

A row with `can_send` has a one-line composer, including rows blocked on a
permission: the message waits in Claude Code until the prompt is answered in
the terminal, which is the honest outcome, and the row says the session is
blocked. Under the composer, the row shows the person's last five messages
to it, each with its state in words ("delivered 12:41", "not delivered: the
session ended", "may not have arrived, check the terminal"). The answer
itself was left in the terminal and the transcript; since the amendment of
2026-12-08 the row keeps the last one.

### 5. Operations

On the registry of ADR-0068, REST only:

- `sessions.send` (person only, §1);
- `sessions.messages` (person only: the caller's messages to their open
  sessions, last five each);
- `sessions.messages_claim` and `sessions.message_outcome` (the opening
  credential, like the ADR-0078 writes).

`sessions.open` gains `accepts_messages`; the list row gains `can_send`. No
MCP tool is added: a model has no part in this path. `install-hooks --relay`
is how a machine opts in: it writes the hooks with the relay enabled, and the
hooks open sessions with `accepts_messages`.

### 6. The server knows no host; the relay is the host's adapter

The server's record, states and operations name no socket, token, frame or
host, and the session's `agent` is displayed and never branched on in this
path. Everything specific to Claude Code is in the relay, a client of the two
relay operations like any other. Another host whose session can receive text
from a local process gets a relay of its own against the same operations; on
the server it adds nothing: since 2026-12-22 (task 693520a9,
[ADR-0121](0121-a-run-executes-in-a-client-of-the-hub.md)) the session's
`agent` is a key the host declares, matched and never branched on, where it
was a closed type that each host had to widen. A host
with no such path opens its sessions without `accepts_messages`, and they
show no composer.

### 7. Retention

Messages are deleted 30 days after their session closes, by the idle sweep
that already closes stale sessions, and with the session if it is erased.

*Since 2026-12-22 (ADR-0121, amendment, decision 8):* a request to end a
session an orchestrator drives is neither abandoned nor deleted while its
machine is off. The idle sweep closes the row; the agent may be alive.

## Phases

- **A.** Table, migration, service, the four operations on the registry,
  `accepts_messages` on open, `can_send` on the row, `not_delivered` on the
  three close paths, the uncertain state, the retention sweep, and the
  minute throttle on `last_used_at`. Tests against Postgres, including the
  refusal to every non-person caller and to another member, a claim raced by
  two callers that only one wins, a resumed session whose old messages stay
  `not_delivered`, and a second outcome that changes nothing.
- **B.** The Claude Code relay in `mycelium-hook`: start on `SessionStart`,
  the lock, the process check, the claim loop, the two lines it writes
  (pinned by a test), `install-hooks --relay`. One test runs against a real
  Claude Code session in tmux, armed by an environment flag, and is recorded
  failing against a frame Claude Code does not read. (The record first said
  "against a relay without the auth line"; measured, that relay delivers on
  Linux, so it is no negative control.)
- **C.** Web: the composer on rows with `can_send`, the messages and their
  states, i18n in it and en, the browser suite selecting by role.

## Alternatives rejected

- **Channels, the documented push path.** They also relay permission
  prompts, which the inbox cannot. But a session hears a channel only if it
  was launched with `--channels`, plus the flag that turns off the allowlist,
  on every launch; none of the 10 sessions measured were. They remain the
  route for answering a permission prompt from the page, a later record.
- **tmux `send-keys` into the pane.** It types into whatever the pane shows
  (a permission dialog, a half-written prompt, a pager), cannot know whether
  the text arrived, and mixes the person's keystrokes with the page's.
- **A `Stop` hook that blocks the end of a turn with the pending message.**
  It reaches a session only while it ends a turn, never one already waiting
  for its person, which is the session the page lists first.
- **One relay per machine.** It would have to hold every session's token.
- **Sending from the CLI or over MCP.** Both are model-reachable; see §1.
  (Amended 2026-12-22: the CLI in an unlocked terminal is the person, and
  may send; [ADR-0121](0121-a-run-executes-in-a-client-of-the-hub.md), task
  3bc9000d. Over MCP stays rejected.)
- **Messages in the sessions list.** Every member and their agents read it;
  see §1.
- **Automatic retry of an unconfirmed message.** An instruction is not
  idempotent; see §3.
- **A long-poll woken by `LISTEN`, and a relay heartbeat.** See §3.
- **A secret of the relay's own, so that only the relay can claim**
  (proposed by the review). It would stop another process holding the CLI
  token from claiming a session's messages, reading them and reporting them
  delivered. It does not stop anything those processes cannot already do on
  this machine: with `ptrace_scope` 0 any of them can attach to the relay and
  read the secret, any of them can read every session's transcript, and any
  of them can kill the relay. A process of the person's own user is inside
  the boundary this design protects, so a key against it would be ceremony.

## What this does not cover

- **Answering a permission prompt from the page.** The inbox cannot approve
  anything, by Claude Code's design; a session blocked on a permission still
  needs its terminal. The route is the channel permission relay, which needs
  sessions launched with `--channels`; it is the next record. (Amended
  2026-12-22: a session started by the orchestrator of
  [ADR-0121](0121-a-run-executes-in-a-client-of-the-hub.md) has its prompts
  answered as decision requests, and its messages written on its own input
  instead of the inbox. The gap stays for a session started in a terminal.)
- **Processes of the same user.** Any of them can claim, read or swallow a
  message meant for a session on that machine, using the CLI token; see the
  last rejected alternative. The boundary this design holds is between
  people and between workspaces, and between a model and the send.
- **A stolen web session.** The web app authenticates with a bearer token,
  not a cookie, so a forged cross-site request carries no credential; a
  script running in the page (XSS) or a stolen token can send to every
  session of that person that runs a relay, with the person's own power. The
  relay is an opt-in per machine for this reason.
- **A compromised Mycelium server.** It could write text into every session
  that runs a relay, at any time, including idle ones. It already writes the
  instructions every connected session reads at its start and every tool
  result it returns, so what is new is the timing, not the reach. It cannot
  approve a permission; in a session in auto mode, text is enough to cause
  actions. Signing messages in the browser with a key only the person holds,
  checked by the relay, would close this; it is not designed here.
- **The frame format.** It is not on Claude Code's public page. If it
  changes, the socket accepts the write and drops the message, and the
  relay reports `delivered`; the page would show a delivered message on a
  row whose attention did not move. Measured in phase B: a frame with
  another `type` is written without an error and never reaches the
  session. The armed end-to-end test notices it first, and was recorded
  failing against that frame.
- **The auth line proves nothing on Linux.** Measured in phase B on 2.1.332:
  a message with no auth line, and one with a wrong token, reach the
  session all the same. The relay sends the documented line, which Windows
  requires, but on Linux any process of the user can write into any
  session, with or without this design (see processes of the same user).
- **`crossSessionInbound` set to `hold` or `refuse`.** Measured in phase B:
  with either, the message did not reach the session within a minute, and
  the socket took the write without an error, so the relay reports
  `delivered`. A person who sets either should not run the relay on that
  machine.
- **A session without hooks**, or started before they were installed, has no
  relay and shows no composer.
- **Windows**, where the auth line is required and the socket is a named
  pipe, is not built.

## Amendment (2026-12-08, task 7150f74f): the row keeps the last exchange, and a person closes a session through its inbox

§4 said the answer is in the terminal and the transcript and that this
record does not copy it. Measured by Angelo on 2026-12-08: from the page he
could not tell what to write to a session without going to its terminal to
read what it had said, and he could not end a session from the page at all.
The first draft of this amendment showed the first 1 500 characters of the
answer, and that cut off exactly what he had to answer: the answers follow
the rule "state in the first line, question at the end", and in three
measured answers of 2 415, 2 415 and 1 705 characters the question began at
characters 2 096, 2 096 and 1 606.

**Decision.**

- **The last exchange is kept, and only the last.**
  `agent_session_exchanges` (migration 0080) holds, per session, one row:
  the person's last prompt (at most 4 000 characters), the agent's last
  answer whole (at most 16 000), when the turn began and when it was
  answered. The hooks send the prompt on `UserPromptSubmit` and the answer on
  `Stop` (`last_assistant_message`, which Claude Code passes to `Stop`); a
  message from the page delivered by the relay is the prompt of the turn it
  starts. A prompt replaces the whole row, an answer completes it. The row is
  deleted in the transaction that closes the session, on every close path
  (`close_session`, `reconcile`, `close_idle`, and the close below), and
  with the session or the person who opened it.
- **Secrets are redacted by the server before the row is written, and by
  the machine before the text is sent**, with one set of rules
  (`core/src/mycelium_core/redact.py`): private key blocks, credentials
  with a published prefix (Mycelium's, Anthropic, OpenAI, GitHub, GitLab,
  Slack, Stripe, Google, AWS key ids), JSON Web Tokens, the value after
  `Bearer` or `Authorization: Basic`, the password in a URL, and the value
  assigned to a name that says it is a secret, in shell, dotenv, JSON,
  YAML, INI and TOML styles, in an option or a query parameter
  (`--api-key=...`, `?api-key=...`) and in an HTTP header (`X-Api-Key: ...`),
  and the password of a `.netrc` entry (`machine <host> [login <user>]
  password <secret>`). The words that say a name holds a secret are one
  list, read by every rule that reads a name, and a key's two words take
  `_`, `-` or nothing between them: when each rule kept its own list, a
  spelling added to one (the hyphen, for the header) was missing from the
  others (`--api-key=...` passed; verification of 2026-12-12), and a test
  generated from the list crosses each spelling with each form. A `.netrc`
  entry is recognised by its grammar at both ends: it begins a line or a
  quote, and its password is followed by the end of the line, the quote
  that opened it or the next word of the grammar; its words alone are
  also English and Italian prose (`set the default password on the build
  machine`). The server's pass is in `record_turn`, the only path
  that writes `agent_session_exchanges`, so a message written on the page,
  which becomes a prompt from its body on the server, and a host that does
  not redact are covered as the hook is; the first version redacted on the
  machine only, and a token written in the composer was read whole by every
  member (verification of 2026-12-09). The machine's pass stays: what never
  left the machine cannot leak from the server or from a log on the way.
  The CLI is installed without the core, so it ships a copy of the module
  generated by `scripts/gen_cli_redact.py`, and a test fails when the copy
  differs from the source. The rules run in time linear in the text, by
  construction (the module says how), because the server runs them inside
  the request on up to 16 000 characters; the first ones were tried from
  every position of a run of name characters, and took 13 seconds on 1 000
  characters (verification of 2026-12-11).
- **A turn has an identity, and an answer is stored only under its own
  turn** (migration 0082). The hooks run asynchronously and the server sees
  them in the order they arrive, so the first version stored turn 1's slow
  answer, arriving after turn 2's prompt, as turn 2's answer (verification
  of 2026-12-09). The hook now sends a turn key with the prompt and again
  with the answer: Claude Code's `prompt_id`, which it passes to both
  `UserPromptSubmit` and the `Stop` of the same turn. Measured on 2.1.340:
  in print mode over two turns and interactively over a typed prompt and a
  message written into the inbox, the two hooks of a turn carried the same
  id and each turn a new one; nothing is derived on the machine. A
  `your_turn` or an answer naming another turn than the row's is the late
  end of an earlier turn: its answer and its attention are dropped, and
  only that the session was heard from is kept. A prompt naming the turn
  already stored (its answer arrived first) completes the row instead of
  replacing it.
- **A page message and the host's report of it are one turn.** The
  delivery of a message written on the page begins a turn on the server,
  and the host's prompt hook fires for the same text (measured as above).
  Whichever arrives first, the row ends with one turn. If the hook's report
  is first, the delivery writes nothing: a turn began after the message was
  claimed. If the delivery is first, the row names the message (migration
  0085), and a prompt without a key carrying the same text, while the
  message is still named, is that turn reported again: it keeps the row
  and clears the name, so a later prompt with the same text is a turn of
  its own. Another delivery is never that report, whatever its text: the
  released CLI sends no prompt, so nothing clears the name, and two page
  messages reading "continua" were one turn, the second keeping the first's
  start and touched tasks (verification of 2026-12-12). A prompt with a key replaces the delivered turn with its key, as
  any keyed prompt does. The message's id cannot be the key the ends name:
  the released CLI sends no key, and a host that names no turn does not
  know which message its prompt came from; it is what tells the server
  which of its own prompts the host is reporting.
- **Without a key, the server counts the turns open since the last end**
  (`prompts_unanswered`, stopped at 2). This is the case of every session
  of the released CLI (2.6.4, measured from its source: its hook sends
  `working` and `your_turn` and nothing else, only when the attention
  changes, and its relay reports each delivery), of a host other than
  Claude Code, and of a Claude Code that passes no `prompt_id`. A
  delivery, or a prompt without a key, begins a turn, and counts once
  however many reports it has (above). Any end without a key closes the
  open turns and sets the count to 0, whether or not it carries an answer:
  an end with nothing in it is all the released CLI sends at `Stop`, and
  the first version, which closed turns only on an answer, read the second
  page message of such a session as crossing the first and dropped its
  `your_turn`, so the page showed the session working for ever
  (verification of 2026-12-11). An end is taken when at most one turn is
  open, and its answer is stored when exactly one is, the turn it answers;
  it is dropped with its answer and its attention when two are open: it may
  be the first one's, and the second one's own end is still to come.
- **The row shows two pieces of the answer, chosen without a model**
  (`core/src/mycelium_core/session_excerpt.py`): its first non-empty line
  (the state) and the paragraph holding its last question mark that ends a
  sentence, with the numbered options written under it; when the answer
  asks nothing, its last paragraph. A `?` in a URL, in inline code or in a
  fenced block is not a question. The whole answer is one click away on the
  row, and the composer stays where it was.
- **Who reads it: the members who see the session.** The exchange is part
  of `sessions.list`, which every member of the workspace reads, and over
  MCP (`sessions_list`) their agents too, as they read the rest of the row
  (ADR-0078 §6). This reverses, for the last exchange only, §1's "messages
  are never in `sessions.list`": a person's messages to a session stay
  readable by their author alone, and the prompt that a delivered message
  becomes is readable as the row is.
- **A close is a message of its own kind.** `agent_session_messages.kind`
  is `text` or `close` (migration 0080); a close has an empty body.
  `sessions.request_close` (REST, person only, the person who opened the
  session, like `sessions.send`) queues one, and answers the waiting one
  instead of queueing a second. A relay says at every claim which kinds it
  carries out, and a relay released before closes existed says nothing and
  is given text only: it would write the empty body into the session and
  report it delivered. The Claude Code relay ends the session's process with
  `SIGTERM`, which ends it as an exit typed in it does and runs its
  `SessionEnd`; if the process is still there after 10 seconds it kills the
  session's tmux pane (`TMUX_PANE`, which closes the window when it was the
  only pane), then sends `SIGKILL`, and reports `delivered` only once the
  process is gone, `failed` otherwise. Writing `/exit` into the inbox was
  measured not to do it on Claude Code 2.1.340: the text reaches the model
  as a message from another session, and the model declines to end its
  session on a peer's word. A `delivered` close closes the session on the
  server, if `SessionEnd` has not already, and closes its workers, freeing
  every task they held, logged as the person's act: the person said the work
  is over and the process is known to be gone, so nothing still writes under
  those leases. A `failed` close changes nothing.
- **A person marks a finished session seen** (`agent_session_seen`,
  `sessions.mark_seen`, REST, person only). A session whose turn has ended
  and whose last answer this person marked seen leaves the group that waits
  for them, into a group of its own below the working sessions, for that
  person only; it stays open. The next answer, or a new change of state,
  brings it back. A blocked session is never seen: it cannot go on whatever
  the person has read. Only a person marks: an agent that could would empty
  the group that tells the person who needs them.

**The store, by the rule for stores of personal data.**

| | |
|---|---|
| name | `agent_session_exchanges` (and `agent_session_seen`, a time per person and session) |
| what | the last prompt and the last answer of each open session, redacted by the server whatever wrote them |
| how long | one turn, and only while the session is open: overwritten at every prompt, deleted when the session closes by any path, the idle sweep's included (three silent days with no open worker). Decided by Angelo on 2026-12-08 (task 7150f74f) |
| who reads it | the members who see the session, and their agents over MCP |
| erasing one person's data | closing their sessions (from the page, from the terminal, or by the sweep) deletes their exchanges; deleting the person deletes their sessions and everything above with them |
| what it does not protect | an answer can quote a client's data or a secret the redaction does not recognise (a bare random string, a password written as prose, one split across lines). It stays in the workspace of the session's project, the boundary every other record there has, and no further |

**Consequences.**

- The row answers "what should I write to it" without the terminal: the
  state, the question, the prompt it answered, the whole answer on demand.
- Measured on 2026-12-09 over the final answers of 1 078 local Claude Code
  transcripts (4 291 answers, median 808 characters, the longest 5 554, none
  over the 16 000 kept): 1 113 end a sentence with a question mark, and in
  552 of them the last question begins past character 1 500, where the first
  draft would have cut it. The last question is on the row in 1 106 of the
  1 113 by an independent reference (the last `?` followed by a space or the
  end); in the other 7 the row shows a later question that reference does
  not count (a `?` before a closing parenthesis or emphasis), so in none is
  a question cut off. The transcripts were read on the machine and nothing
  of them is in the repository.
- The CLI view and the page say what a session touched in its last turn
  (ADR-0078, amendment of the same day), so a session that has just
  delivered a task no longer reads "no task".
- A close from the page frees the leases of a session whose agent may not
  have given them back, which until now only the lease deadline did.

**Limits.**

- The redaction recognises shapes, not secrets. What it misses reaches every
  member of the workspace. Names it does not read as a secret's: one with a
  dot between a key's words (`api.key`), a header whose name says key
  without saying api, private or access (`Ocp-Apim-Subscription-Key`), an
  option whose value follows a space (`--api-key v`), and outside JSON an
  unquoted value of letters only (task f83f4e32).
- A `.netrc` password is recognised only where its entry opens at the start
  of a line or of a quote, after `machine <host>` or `default` and at most a
  `login` or `account`, and only when its value ends the line, the quote or
  comes before the next word of the grammar. Not recognised: an entry
  begun mid-line outside quotes, a password written after a `macdef` or
  after both a login and an account, a comment inside the entry, a quoted
  login, an escape in the value, an entry over several lines inside a JSON
  string (its line breaks are the two characters `\n`; task f83f4e32).
  Taken although it is not a password: the word after `password` in any
  line or quoted text that begins with `default` or `machine <word>`, at
  most a `login` or `account` and its word, then `password` and one word,
  when that word is followed by the end of the line or of the quote, or by
  a word of the grammar (`login`, `account`, `macdef`, `machine`,
  `default`) and whatever follows it (`Default password policy` as a
  heading, `"default password policy"`, `Default password reset login
  flow`): it has the shape of an entry, and the rule reads shape.
- The hooks run asynchronously. An answer whose prompt has not arrived
  yet, while the row still shows the previous turn (a turn shorter than the
  hook's start, about a second), names another turn and is dropped with
  its `your_turn`: the row then shows the turn as running until the next
  answer. Only on a session's first turn, with no row yet, is the answer
  kept for its prompt.
- For a host that names no turn, an answer two turns late, arriving after
  an earlier late one was dropped and one new prompt has arrived, is still
  shown under the wrong prompt.
- Without a key, two turns open means one end is still to come. A host
  that ran two prompts as one turn, with one end, would leave the session
  shown working until its next report. Not measured: whether Claude Code
  does so with a message written into the inbox while a turn is running.
  The released CLI's typed prompts are not reported, so for it the count is
  of page messages only.
- The host's report of a page message is recognised by its text after
  redaction. A host that changes the text it was given (wraps it, trims
  more than its ends) makes its report a second turn, and the answer is
  then dropped as crossed, never shown under another prompt.
- Attention other than the end of a turn (`working`, `blocked`) is still
  taken by arrival.
- `last_assistant_message` is Claude Code's. A host that does not pass the
  answer to its stop hook shows the prompt alone.
- A `SIGTERM` ends a turn in progress; the person is asked to confirm on the
  page for that reason, and nothing is asked of the session first.
- A close claimed by a relay that crashed before reporting stays `claimed`,
  is shown as uncertain after two minutes, and closes nothing: the session
  then ends as any other session whose process is gone, by the next
  reconcile.
- The tmux pane is the one the session's environment names. A session not
  started in tmux has no second step before `SIGKILL`.

## Amendment (2026-12-17, task da64d473): the server wakes a session with a message that carries no text

Approved by Angelo on 2026-12-17 with the package of a study of
coordination between agents (Mycelium note d7ebaab2, §2 and §6, answer
"1"); written on 2026-12-21.

**Context.** Three open tasks each need a session to learn that something
addressed to it is waiting while nobody types into it: the doorbell of a
decision request answered on another channel (ADR-0122, task 4fd0eee5), an
agent's question or a dependency released for another agent's session (task
a34c214c), and a verification sending work back to its author (task
4d096747). Each had planned its own path. The only path into a running
session is this record's inbox, and this record allows a message only from
a person, with good reason: a message is a prompt, and an agent that could
write one would make another session execute its text. The `close` kind
(amendment of 2026-12-08) already showed that a message can carry a
fixed meaning instead of text: its body is empty, the check constraint says
so (`kind IN ('text', 'close')`, `models/agent_session_message.py`), and the
relay carries it out without reading anything.

**Decision.**

- **A third kind, `wake`, with an empty body**, held by the same check as
  `close`. Its meaning is fixed: there is something for you in the hub.
- **Only the server enqueues it.** No operation, route or tool lets a caller
  write one, a person's included; the server writes it when one of its own
  rules fires (the triggers belong to the tasks above). The refusal of a
  `text` message from anything that is not a person stands unchanged.
- **The relay writes a fixed prompt into the inbox**, held in the relay, not
  received: it says that the hub has something addressed to this session and
  that it is read through the session's own tools. The agent then reads the objects
  addressed to it through the hub as every client reads them, framed as
  data written by others, never as instructions to it. No word of another
  agent, and no word of the object that triggered the wake, reaches the
  session as prompt.
- **Never on a session that waits for its person's decision, and never on
  one the person is using.** A session with an open decision request is
  waiting for the person, and a wake would start a turn while their question
  is still open. A session
  the person is using is theirs, and it counts as in use until its host says
  otherwise: only an idle signal received for the current wait
  (`agent_sessions.person_idle_at`) permits a wake. This is narrower than
  "away" in ADR-0104 (amendment of 2026-12-13), which also counts a session
  that has waited five minutes with no signal: there a wrong guess costs a
  notification, here it starts a turn in a session the person is working
  in. A host that reports its turns but sends no idle signal is therefore
  never woken.
- **One kind, one implementation.** The three tasks share it and land in
  this order: the decision doorbell (4fd0eee5), the wake between agents
  (a34c214c), the send-back to the author (4d096747).
- **Waking a root session with no text is our choice.** What we
  read in other systems is a runtime waking its own subagents, a child's end
  waking its parent, and an agent's message to another conversation starting
  a turn there with that message as the prompt. This record takes none of
  the three: its sessions are peers and none is the parent of
  another, so the first two would wake none of them, and the third is an
  agent writing another session's prompt, which it forbids. A wake with no
  text, enqueued only by the server, rests on our reasons and not on a
  precedent.

**Consequences.**

- A migration widens the check constraint to `kind IN ('text', 'close',
  'wake')` with `body = ''` for `wake`; the relay handles the third kind.
- A `wake` has no author. `author_user_id` is NOT NULL today; the migration
  makes it nullable and a check holds it null exactly when the kind is
  `wake`, so the row never names a person for something the server wrote.
  The code that claims a message and records its outcome reads the author
  and the body of every kind but `close`, so it gains a case for `wake`.
- How often wakes may chain is limited where the triggers live (task
  a34c214c): a wake that would bring no new fact is not sent, and a spend
  cap per window has a switch. The cap is a count of wakes until the cost
  of a wake is measured.

**Alternatives rejected.**

- **A wake that carries the text that caused it.** Rejected: it is an
  agent making another session execute its text, which this record forbids.
- **One mechanism per trigger.** Rejected: three paths into the same inbox
  for the same meaning would drift apart; the plan to merge the three tasks
  into one also falls, since one kind serves them in order.
- **Chain limits inherited from parent to child with a budget in tokens.**
  Rejected for now as more machinery than the measured need: no wake has
  been sent yet, so its cost is unknown.

**Limits.** Only the Claude Code adapter declares the `wake` capability
today (`cli/src/mycelium_cli/hosts/claude_code.py`), so only its sessions can
be woken. The Gemini CLI adapter maps an idle notification too, but declares
no `wake`; whether that host sends the notification was not measured.

## Amendment (2026-12-25, task 32f751d7): what became of a close is read with the rows

A person closed a session from the page; it closed, its row went, and they
read another session's row and believed the close had failed (3 minutes,
2026-12-23). A row that goes says nothing.

**Decision.** `sessions.list` and `attention.today` answer, beside the rows,
`closes`: the caller's last close of each session. While the session is open:
queued, claimed, uncertain, or failed with its reason (for fifteen minutes).
For fifteen minutes after the session closed: when, which tasks its agents
held and lost since the request (released `explicit`, `expired` or
`preempted`, not those they finished or passed on), and which they still
hold until a deadline, which is what a session that ended by itself leaves
(`close_session`). It is read from the messages and the leases, so nothing new
is stored, and it comes in the same answer as the rows, so no read lacks the
row without saying why. Only the person who asked reads it.

**Alternatives rejected.**

- **Keeping the closed row on the page for a while.** The row's groups say
  what each session needs from its person, and a closed one needs nothing; it
  would also have to be taken out of every count.
- **A message on the page that asked, kept in the browser.** A close takes
  from seconds to never, and a reload or the phone would show the row gone
  and nothing else.

**Limits.** A person who does not open the page within fifteen minutes finds
neither the row nor the line. That a relay is not running cannot be known: the
page says after a minute that nobody took the request and that this may be
why.
