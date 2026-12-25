# ADR-0119: A rule restarts a session at a successful boundary, in projects the person authorized, as an experiment

Status: Proposed (2026-12-12; the policy was decided by Angelo in task
ae1d48d1, project mycelium, on the analysis in note 522daf83, project
engineering-handbook; the mechanism below is this record's and is not yet
accepted. Revised twice the same day: a reset is a `/clear` typed by the
launcher that owns the session's terminal, no longer a restart of the
process in tmux; and the order to type it comes from the session's own
`Stop` hook on the server's synchronous decision, no longer from the relay
polling the inbox; §5 says why for both. Revised again on 2026-12-13: the
launcher types only on an order the server redeems, once, and compares the
person's keys with the turn's start the server recorded). Follows [ADR-0081](0081-a-reset-is-recommended-in-the-shadow-before-it-is-decided.md)
and supersedes nothing of it. Extends who may close a session, which
[ADR-0078](0078-a-session-is-what-a-person-steers.md) and
[ADR-0079](0079-a-person-writes-to-a-session-through-its-inbox.md) (their
amendments of 2026-12-08) gave to the opening credential and to the person
who opened it. Relates to [ADR-0063](0063-possession-is-not-state.md)
(possession), [ADR-0115](0115-every-write-by-a-model-names-its-worker.md)
(the worker stamped on every write, which is how a handoff is verified) and
[ADR-0080](0080-a-session-the-machine-lost-is-reopened-by-its-id.md) (a
session stays resumable by its id). [ADR-0134](0134-delivering-is-not-observing.md)
(accepted 2026-12-25, not built yet) has the hook on `Stop` answer through the
host's adapter; what it asks the server and when does not change.

This record decides when a rule, and not the person, may end a coding-agent
session's conversation and start the next one in its place: the boundary it
waits for, the handoff that must exist on the server before anything is
closed, how the conversation is cleared (by the launcher that owns the
session's terminal typing `/clear`) and the old session closed, how the next
conversation takes back what the old one held, who allows it and where, how
sessions are split into the two arms of the experiment that decides whether
it stays, and what it does not cover.

## Context

ADR-0081 records a cost rule's recommendation at every prompt and acts on
nothing. It never recommends a clean restart, on the ground that a restart
costs about what a compaction does. Note 522daf83 measured that ground on
2026-12-12, on Angelo's machine:

| what | measured |
|---|---|
| a fresh session's first call (80 transcripts) | median 46.8k tokens (p25 45.9k, p75 47.9k) |
| context after a compaction (11 compactions) | median 68.4k, plus a summary of about 17.7k output tokens |
| prompts in the shadow log, 2026-11-28 to 2026-12-12 | 919 in 53 sessions; compaction recommended on 756, continued on 600 |
| compactions | 144, all automatic; 0 manual |
| session ends | 38 of 47 `prompt_input_exit` (a person closing), 1 `/clear` |
| prompts with compaction recommended and `HEAD` moved | 187 |
| memoria_v7, Opus 5.5 | `cont` 18/18, `fresh_handoff` 15/18, `fresh_clean` 9/18 |
| memoria_v4, after a failure (Haiku, Sonnet) | continue 0.957, restart without notes 0.916, restart with the same notes 0.584 |

So a restart carries about 21k fewer tokens into every later call than a
compaction and writes no summary, and it is safe for quality exactly when the
work's state is already outside the conversation and nothing has just
failed. That is a successful boundary, not a length threshold. Angelo decided
on 2026-12-12 that a rule may close and restart a session at such a boundary
without him, in projects he authorizes one by one, and rejected the
alternative in which the rule only marks a session "ready" for him to
confirm.

Two facts constrain the mechanism. Claude Code 2.1.346 gives neither the
model nor a hook a way to clear or end its own session (its binary searched
for a hook output field that would: none); what clears a conversation is
`/clear` typed into its terminal. And Mycelium reaches a session from outside
only through its inbox (ADR-0079): a message claimed by the session's relay,
which polls for it every few seconds and sees the session only through the
host's registry. The one thing that knows, without guessing, that a turn has
ended is the session itself: its `Stop` hook.

One more was measured for this record, over the 4 030 turns with a tool call
in this machine's transcripts on 2026-12-12: 582 (14.4%) carry at least one
tool result marked as an error. A boundary that requires a clean turn is
therefore met by most turns, not by a few.

## Decision

### 1. A rule may close a session, on a standing authorization the person gave for its project

Until now a session was closed by the credential that opened it (its own
`SessionEnd`) or by the person who opened it, from the page. A third closer
is added: the boundary rule below, acting on a standing authorization that
the person who opened the session gave for its project.

The authorization is a person's act. `sessions.reset_authorize`,
`sessions.reset_revoke` and `sessions.reset_projects` are REST-only and
person-only, like `sessions.send`: the CLI's token is readable by every
process of the user, so a model with a shell could otherwise authorize
itself, and the authorization is what lets a rule end the person's sessions.
It is stored in `session_reset_projects` (workspace, person, project), the
project being the name the hooks already send (ADR-0078 §1), never a path.
The person sets it on the sessions page, in a folded "Restart experiment"
section that lists the projects and adds or removes one.
Revoking it stops every reset not yet carried out: the authorization is read
when the reset is decided (§4) and again when the next conversation asks to
be accepted as the successor (§6).

What the rule closes is bounded by the conditions in §3 and §4, checked by
the server, so a process that uses the CLI's token to ask for a reset of a
sibling session can only cause the reset the rule would have caused: a
session in an authorized project, in arm B, idle at a boundary, with its
handoff written on the server.

### 2. Two arms, assigned by the server, per session

The experiment compares restarting at a boundary (arm `B`) with what happens
now (arm `A`). The server assigns the arm once, when it first opens a session
whose opener has authorized its project, with probability one half from
`secrets`, and stores it on the session (`agent_sessions.reset_arm`). A
reopening keeps it. A session opened before its project was authorized, or in
a project that is not, has no arm and is not part of the experiment. A
session started by a reset (§6) inherits `B`: the chain of sessions is the
unit that was assigned.

Per session and not per project, because the comparison is of rework after a
boundary, and projects differ in how much rework they have whatever is done
at the boundary; randomizing within the authorized projects removes that
confound. The arm reaches the machine in the answer to `sessions.open`, is
kept in the hooks' state file, and is written into every record of the reset
shadow (§7).

### 3. The boundary, and the instruction to write the handoff

The boundary is read when a turn ends, by a synchronous `Stop` hook,
`mycelium-hook --boundary`, which `install-hooks` adds beside the asynchronous
one. It costs a state-file read and nothing else for a session that is not in
arm `B`. For one that is, the turn is a boundary when all of these hold:

- **nothing failed in the turn**: no tool result marked as an error and no API
  error record among the transcript's records of the turn, which are those
  carrying the `prompt_id` the hook's payload names. Read from the transcript
  rather than from the failure hooks, which are asynchronous and may not have
  written their mark when `Stop` fires;
- **the work moved outside the conversation**: `HEAD`'s reflog in the
  session's directory has an entry later than the turn's first record, or a
  worker of the session moved a task during the turn into a state that checks
  work or ends it (the server answers this one);
- **the turn is ending on its own**: `Stop` fired, which it does not on an
  interrupt, a permission prompt or an API error;
- **the session runs under the launcher** (`mycelium claude`, §5): only the
  launcher can type the `/clear` that starts the next conversation.

The hook then calls `sessions.reset_decision`, which re-checks on the server what
it can (§4) and opens a boundary for the task the session holds, or, when it
holds none, the task it delivered in the turn. The hook answers `Stop` with
`decision: block` and a reason that tells the session to write its handoff
into that task's work note (`get_or_create_task_note`, every write passing
its `worker_id`): what was done, the next step, and the question the turn was
about to ask the person. The session continues in the same turn, writes it,
and ends the turn again. Measured on Claude Code 2.1.346 (print mode, a
hook that blocks the first `Stop` and logs every event): the continuation
fires no `UserPromptSubmit`, keeps the turn's `prompt_id`, and ends with a
second `Stop` carrying `stop_hook_active: true`; so the boundary is not
mistaken for a new turn, and the second `Stop` is where the reset is asked
for. The instruction is given once per boundary: a
`Stop` with `stop_hook_active`, or a boundary already open, is never blocked
again, so a session that does not write the handoff simply ends its turn and
is not closed.

At `UserPromptSubmit` nothing is injected: by then the person has written the
next prompt, and a reset would discard it.

### 4. The server decides at the end of the turn, synchronously, and records it against the turn

At the second `Stop` of the boundary the hook calls `sessions.reset_decision`
again, with the turn's `prompt_id`, and waits for the answer: the turn has not
ended yet. The server answers `reset` only when every one of these holds, and
otherwise answers `none` with why:

- the session is open, opened by this credential, in a project its person
  authorizes now, and in arm `B`;
- the hook reports no failure in the turn; a failure closes the boundary;
- a boundary is open, and no turn of the session began after it;
- **the handoff exists**: a write on a part of the boundary task's work note
  (its `artifact` note, ADR-0029), attributed by the database to a worker of
  this session (ADR-0115, `attribution.writes_by_workers`) after the boundary
  opened. What the session says about its handoff is not read.

A `reset` ends the boundary as `reset` and records on it the `prompt_id` it
was decided at, when that turn began (`turn_started_at`, which the hook read
from the transcript's first record of the turn, on the machine's clock) and
the SHA-256 of a single-use token, which the answer carries and nothing
stores in the clear (`order_token_hash`). The three are set exactly when the
boundary ended in a reset. That row is the reset: nothing is queued, no
message is written to the inbox, and nothing is closed yet. Asked again for
the same turn, the server answers `reset` again with no token and records
nothing more: the order for that turn was handed out once.

### 5. The `Stop` hook orders the launcher; the launcher types `/clear`; nothing is killed

A reset does not end the host's process. The session runs under
`mycelium claude`, a launcher that starts Claude Code on a pseudo-terminal
of its own and passes everything through to the real one: keystrokes,
output, window resizes, signals, and the exit status. The person aliases it
as `claude`. `/clear` is Claude Code's own way to end a conversation and
start the next in the same process: measured on 2.1.346, typed in a
terminal, it fires `SessionEnd` with reason `clear` for the old session id
and, within a second, `SessionStart` with source `clear` under a new one (the
person's own shadow log has three such pairs, 2026-12-08 and 2026-12-12; the
end-to-end runs below have more).

On a `reset` answer the `Stop` hook hands the launcher an order over a
socket in the launcher's directory (mode 0700, in the user's runtime
directory): this Mycelium session, this `prompt_id`, and the token. The
launcher answers at once whether it took the order, and the hook lets the
turn end: it does not block. The hook keeps its connection to the launcher
open until it exits, so the launcher reads the end of that connection as the
hook's exit, which is when Claude Code can end the turn.

**The socket is not a boundary, and the order is not believed.** The
directory keeps out other users, not other processes of the person: the
session's own model runs as the person, its shell inherits
`MYCELIUM_LAUNCHER`, and it can connect to the socket and send an order of
its making, with any session, any turn and any time in it. What makes that
harmless is that the launcher types nothing on an order the server does not
**redeem** (`POST /sessions/reset-redeem`, operation
`sessions.reset_redeem`): with the CLI's credential, the launcher presents
the session, the turn and the token, and the server answers only if it
decided a reset at exactly that session and turn with that token, the order
has not been redeemed, the project is still authorized and the session has
begun no turn since. The redemption is recorded in the statement that checks
it was not (`UPDATE ... WHERE redeemed_at IS NULL`), so an order is redeemed
once however many launchers, or replays, ask at the same moment. The answer
names the conversation the reset is for (the host's session id) and when its
turn began. The single use is the server's alone: the launcher keeps no
list of the orders it took, because an order with the right session and
turn and a wrong token, which the server refuses, would then keep out the
real one for that turn. A model that
reads the CLI's credential can call the decision itself; it then gets a
token only where the server would have decided the reset anyway, after the
handoff, in arm B of an authorized project.

The launcher then types `/clear` and Enter only when all of these hold, in
this order, and otherwise waits:

- **the turn has ended**: the host's registry (`claude agents --json`, 0.1 to
  0.2 seconds a call in the runs below) lists the process as `idle`, asked only after the hook
  exited, never on an answer given before. The hook's exit is not enough on
  its own: another `Stop` hook may keep the turn going, and a line the
  person queued starts the next turn as this one ends. Measured in the runs
  below, the registry said `busy` in every poll begun while the hook was
  running and `idle` at the launcher's first call after its exit;
- **the server redeemed the order** (above);
- **the session is still idle, in the reset's conversation**: a registry
  question asked after the redemption answers `idle`, naming the
  conversation the server named. An answer that is not `idle` ends the
  order: something started a turn in between. `/clear` is typed as soon as
  that answer arrives;
- **the person's input line is empty**: every byte the person types passes
  through the launcher, which counts the line empty at the start and after
  an Enter with nothing typed after it, and not empty after any other key,
  including those that leave no text. Escape followed by Enter (Option or
  Alt with Enter) inserts a new line in Claude Code's input and is not an
  Enter. It cannot see the line, only the keys, and a line it is not sure
  of is not empty;
- **no line was submitted since the turn began**: a line the person
  submitted after the turn's first record (their own `/clear`, or a prompt
  queued for the next turn) voids the order, because the conversation it
  names may have gone on. The launcher stamps each Enter itself, when it
  reads the key, before Claude Code does; what it compares them with is the
  turn's start the server recorded with the decision and returned on the
  redemption, never a time in the order. The turn's record is stamped after
  its Enter, to the millisecond, so the Enter that began the turn is never
  taken for a later one. The launcher cannot tell that Enter from a later
  one by the keys alone: the registry says nothing of turns, and an Enter
  followed by an order looks the same whether it began the turn or was
  queued during it.

Between `/clear` and its Enter the launcher waits 0.3 seconds, for Claude
Code's input to take the command whole, and asks the registry once more:
a session that is no longer `idle` gets the typed text erased (one
backspace per character) and no Enter, and the order ends. Keys the person
types in that window are held, and passed on after the Enter, to the next
conversation. An order waits at most 30 seconds from its arrival; one not
carried out by then (the hook never exited, the person was typing, a line
was submitted, the registry never said idle, the server did not redeem it)
is **missed**: the launcher records it with the reason in the hooks' log and
in the reset shadow (§7), and it is not tried again. While an order waits,
a second one is refused. A session not
started under the launcher is never asked for a handoff at all (§3):
nothing could type `/clear` into it.

The close of the old session is the server's, done when it accepts the
successor (§6), through the same `close_on_request` a person's close from
the page uses: the old session is closed if its own `SessionEnd(clear)` has
not closed it already, and its workers are closed and what they held is
freed, logged as the rule's act on the person's authorization
(`asked_by: rule`). The successor opening is the proof that the reset
happened, and the only one.

A person's close keeps its own path through the inbox and the relay
(ADR-0079's amendment): `SIGTERM`, then, for a session in a tmux pane,
`tmux kill-pane` after ten seconds, then `SIGKILL`. The relay carries
nothing of a reset.

**Why the session's own `Stop`, and not the relay.** The second version of
this record queued the reset as an inbox message of its own kind, which the
relay claimed at its next poll and passed to the launcher, which then asked
the registry, every second, whether the session had become idle. Its
verification found what that shape costs: the relay read which conversation
the process was in at one moment and the launcher acted at another, so a
`/clear` the person typed in between could have the reset land on the next
conversation; an idle answer given for one order could be read by the next;
and a revocation between the claim and the successor's start was not seen.
Each was patched, and each patch was a guess about a moment the relay and
the launcher could only observe from outside. The decision does not need to
be made from outside: the turn's own `Stop` is the event that ends it, the
server can decide while the hook waits, and the hook can tell the launcher
directly, naming the turn. What is left to observe is only the few hundred
milliseconds between the hook's exit and Claude Code accepting input, which
the launcher reads after the exit. The verification of that version found
one more distance, between the decision and the order: the launcher typed on
any well-formed order its socket received, took the turn's start from the
order, and took the same order twice, so a process of the person could clear
the conversation past every check the server makes. The order is now a claim
the launcher checks with the server, once, right before typing, and the
times it compares with are the server's record and its own.

**Why `/clear` typed by the terminal's owner, and not a restart.** The
first version of this record ended the process and started a fresh
`claude` in the same tmux pane (`respawn-pane`), and its end-to-end run
(below) worked. What that run also showed is what a restart costs, all of
it from replacing the process rather than its conversation: the fresh
`claude` is found by the person's shell configuration, which in one run
started a different `claude` with a second set of hooks; the old command
line's flags (model, permission mode, settings) are lost; the old process
must be made to go, with a kill escalation for one that does not; and it
needs tmux, because only a multiplexer can start a process in the place of
another. `/clear` keeps the process, its flags, its MCP connections and its
terminal, and has Claude Code itself end the conversation and fire the
hooks it fires for a person's `/clear`. What it requires is someone to
type it, and typing into a session is safe only for whoever sees every key
the person types: ADR-0079 rejected `tmux send-keys` because keystrokes
sent from outside land on whatever the person is doing. The launcher owns
the terminal, so it knows. tmux was one possible owner of the terminal, not
the requirement; the launcher is the one that sees the person's input.

### 6. The next conversation, in the same process, takes back what the old one held

When the launcher types `/clear` it writes, in its directory, which
Mycelium session the reset ends and the `prompt_id` it was decided at. The
`SessionStart` hook that fires with source `clear` in a process whose
environment names a launcher takes that record (it is deleted on reading,
so no later `/clear` reads it again) and opens its own session with
`succeeds` and `succeeds_prompt`. A `/clear` the person types finds no
record and succeeds nothing; a start that is not a `clear` never reads it.

The server accepts the succession only for a session this credential
opened, whose last reset was decided at the end of the turn
`succeeds_prompt`, that has begun no turn since (a session that went on was
not cleared for that reset), whose project its person still authorizes, and
that has no successor yet. Anything else is refused, and the new
conversation opens as an ordinary session that takes nothing back; the hook
logs why. The new session inherits arm `B`, and accepting it closes the old
one (§5). The answer names the task and its work note.

The handoff reaches the new conversation through the `SessionStart` hook's
`additionalContext`. Since 2026-12-19 its text is the one every session's
start gets, composed by the server
([ADR-0127](0127-a-session-is-told-at-its-start-what-there-is-to-do.md)): the
context of the task the successor takes back, handoff included, with the call
that takes it, `task_lease_acquire`, when the old session held it, or the one
that reads the handoff, `task_handoff_get`, when it had delivered it. The hook
adds only the join key. A `task.lease.held_by_other` means someone took it in
between: the agent says so and does not work on it.

A cleared conversation does nothing until a prompt reaches it, so the
launcher types one. The `SessionStart` hook tells the launcher, over the
same socket, what the server answered, and holds its connection until it
exits, as the `Stop` hook does. Once an accepted successor of the clear the
launcher typed has been reported, and that hook has exited, the launcher
types the literal "Continue from the handoff." and Enter, under the guards
of `/clear` (§5): the registry, asked after the hook's exit, lists the
session `idle`; the person's input line is empty; no line submitted by the
person since the launcher's own `/clear` (a person who wrote to the new
conversation first is not prompted over); keys typed between the text and
its Enter held and passed on after it. The prompt only starts the turn;
what to do is in the start context. It is typed only after a clear the
launcher typed itself: a report naming another session, or arriving with no
order waiting, is refused; a refused succession, or no report within 15
seconds, is not prompted. A prompt not typed within the order's bound (30
seconds) is not retried: the launcher records it with the reason, and the
sessions page marks the successor as waiting for a prompt, which it reads
from the server's own record of turns (a successor no prompt has reached),
not from the machine's word.

The prompt is typed rather than left to the person for three reasons. Its
keystroke risk is the one `/clear` already carries, under the same guards.
The person opted the project in to resets that happen without them (§1).
And a successor that waits for its person defeats the purpose of the
reset, which is to carry the work on clean, and leaves the task's lease
free until they come back: the close freed it (§5), and only the
successor's first turn takes it back.

The old conversation stays resumable (`/resume`), as any cleared one is.

### 7. The shadow records the arm, and the summary splits by it

Every record of the reset shadow carries `arm` (`A`, `B`, or null outside the
experiment), read from the hooks' state file; a start's record is written
after the session is opened, so it carries the arm the server drew. Five
events are added: `boundary` (the handoff was asked for), `reset` (the server
decided the reset; it names the Mycelium session it ends), `clear` (written
by the launcher: whether it typed `/clear` for that reset, why not, how long
after the `Stop` hook's exit, and what the registry answered), `successor`
(written by the new conversation's start: the session it succeeds, and
whether the server accepted the succession) and `successor_prompt` (written
by the launcher: whether it typed the successor's prompt, why not, and the
same timing). What follows a prompt is `reset` when the session ended by
one, although the old session's `SessionEnd` reads `clear`: the `reset`
record comes first. `mycelium session reset-shadow summary` prints its
table once per arm, and above them the resets decided, how many were
missed, how many a successor took over, how many have none, and how many
successors wait for a prompt.

A reset with no successor is the state the experiment must not hide. On the
server it is a boundary ended in a reset with no session succeeding it; on
the machine the launcher logs every missed order with its reason, and the
shadow, which sees both ends, counts it. A session not under the launcher
is never reset, and the shadow keeps recording it as before.

The shadow keeps its own three switches (ADR-0081). The boundary rule does
not depend on them: it acts in arm `B` of an authorized project whether or
not the shadow records, and a project whose shadow is off is not measured;
the hooks' log records a missed order either way.

## The end-to-end runs, 2026-12-12 and 2026-12-13

All ran on this machine with Claude Code 2.1.346, interactive, against
the API of this branch on 127.0.0.1 and a disposable database. The CLI's
configuration and state were in a scratch directory (`MYCELIUM_CONFIG_DIR`,
`MYCELIUM_STATE_DIR`); `claude` was started with
`--setting-sources project,local` and only the local MCP server, so neither
the person's own hooks nor the production server took part. The scratch
project was a git repository whose `.claude/settings.json` installed this
branch's hooks; the project was authorized through the REST surface by a
person signed up on the local server, and a task was created for each run.
The person accepted Claude Code's trust prompt for the folder once, by hand.
Before and after each run the files of the person's own Mycelium state and
configuration were hashed: the runs changed none.

**The restart, in tmux (superseded).** The first mechanism was run in a
tmux server of its own. A reset succeeded (session `13e14116`, successor
`1e68d1f8`, which took the task back), and a reset that tmux refused was
recorded `failed` with the session and its lease kept. It also showed the
costs that §5 lists: the relay first sent `SIGTERM` before the respawn,
which with a real Claude Code would have left the pane with no session; the
fresh `claude` was found by the person's shell configuration, which in one
unisolated run loaded a second set of hooks, and two `SessionStart` hooks
then opened the same host session at once, one getting a database unique
violation (HTTP 500). That 500 is a defect of the server's own, recorded as
open.

**The launcher, ordered by the relay (superseded).** With the reset queued
in the inbox and carried to the launcher by the relay, a reset succeeded
(old session `99a76924`, successor `776c7604`, which took the lease back 6.7
seconds after it was released), and one whose successor never started was
recorded `failed` after 15 seconds, with its lease kept. The verification of
that version found the races §5 names.

**The launcher, ordered by the `Stop` hook (superseded by the redeemed
order below).** `mycelium claude` ran on a
pseudo-terminal owned by a small driver in a systemd user scope of its own,
no tmux; the scratch project's hooks were those `install-hooks --apply`
writes, without the relay, and the server's inbox held no message during
the runs. A second process polled the registry every 0.2 seconds. A reset
that succeeds (old session `ba1f4c8a`, task `ffca4820`, times UTC, from the
server's rows, the shadow and that poll):

| time | what happened |
|---|---|
| 16:41:04.4 | the person's prompt: open the worker, take the task, commit a line |
| 16:41:10.8 | `task_lease_acquire` by the session's worker |
| 16:41:15.4 | first `Stop`: the server opened the boundary (`head_moved`, task held); the hook blocked once with the instruction |
| 16:41:24.203 | second `Stop`: the handoff was on the work note; the server decided the reset, recorded against the turn `ee9b8870` |
| 16:41:24.213 | the registry, polled while the hook was still running: `busy` |
| 16:41:24.307 | the `Stop` hook exited (the launcher read the end of its connection); the launcher's one registry call, begun then: `idle` |
| 16:41:24.812 | `/clear` and its Enter, 0.505 s after the hook's exit (0.3 s of it the wait before Enter) |
| 16:41:25.273 | `SessionEnd` (`clear`) closed `ba1f4c8a` |
| 16:41:25.737-.800 | the server accepted the successor `3beb707f` (arm `B`, `succeeds = ba1f4c8a`): the old lease released, the old worker closed |
| 16:41:25.886 | the successor's `SessionStart` hook exited |
| 16:41:26.396 | "Continue from the handoff." and Enter, 0.51 s after that exit, on one registry call answering `idle` |
| 16:41:26.820 | the successor's first turn began; no person wrote anything |
| 16:41:31.1 | `worker_open` with the new join key |
| 16:41:33.124 | `task_lease_acquire`: the lease taken back, 7.4 s after it was released |

The agent read the handoff, found no question recorded, and asked the person
how to close the task, the workflow having no checking station. In both
transitions the registry turned from `busy` to `idle` within the first call
begun after the hook's exit: typing at the exit itself would have raced it
by at most that call.

The server says no (the same process, conversation `3beb707f`, which held
the task): the person asked for another commit and told the agent not to
write the handoff. The first `Stop` opened the boundary (16:42:41.3) and
asked for it; the agent ended the turn without it; at the second `Stop` the
server answered `none` (`no_handoff`). No order was sent, nothing was typed,
the boundary stayed open, and the conversation went on as it was.

The successor refused after a revocation: in the next turn, with the
handoff written, the server decided the reset at 16:43:54.640; a watcher
revoked the project through the REST surface at 16:43:54.779; the hook had
exited at 16:43:54.690, and the launcher typed `/clear` 0.463 s after.
The new conversation's `SessionStart` asked to succeed `3beb707f` and was
refused (`session.succession_invalid`); it opened as an ordinary session
with no arm, the launcher got the refusal and typed no prompt, and the old
worker kept its lease (see the limits).

The person quit with `/exit`; the launcher passed Claude Code's exit status
through (0) and removed its directory.

**The redeemed order, 2026-12-13.** The same setup on Claude Code 2.1.346,
with this revision: the order carries the decision's token, the launcher
redeems it before typing, and the reset shadow was on for the scratch
project only. Two resets ran in one process, one after the other. The first
(session `1eb9f58a`: turn begun 08:48:48.664 UTC, boundary 08:49:07.8,
reset decided 08:49:20.400 and redeemed 08:49:20.820, old session closed
08:49:22.003) had its successor `5712ad94` opened at 08:49:22.629, which
took the task back and read the handoff with no human prompt. The second,
from that successor, has its timings in the shadow's `clear` record:

| time (UTC) | what happened |
|---|---|
| 08:51:21.822 | the person's prompt: another commit, keep holding the task |
| 08:51:27.8 | first `Stop`: boundary opened (`head_moved`, task held); the hook asked for the handoff |
| 08:51:41.255 | second `Stop`: the server decided the reset, recorded against the turn `159d582d` |
| 08:51:41.349 | the `Stop` hook exited |
| 08:51:41.609 | the order redeemed, 0.274 s after the hook's exit |
| 08:51:42.358 | `/clear` and its Enter, 1.009 s after the hook's exit; the registry was asked three times (before the redemption, after it, before the Enter), all `idle` |
| 08:51:42.934 | `SessionEnd` (`clear`) closed `5712ad94` |
| 08:51:43.586 | the successor `0f5929aa` accepted (`succeeds = 5712ad94`) |
| 08:51:44.414 | "Continue from the handoff." and Enter, 0.717 s after its start hook's exit |

The registry question whose `idle` answer let the Enter go began 0.229 s
before the Enter (`idle_to_enter_s`); on the successor's prompt it was
0.203 s. That is the residual window of the limits below, measured.

Then, with the session idle, orders were sent to the launcher's socket by
hand, as any process of the person can: a made-up session and turn with no
token (refused by the launcher before asking: the order carries no token);
a made-up session with a token (the server answered 404); the open session
`0f5929aa` with a turn the server never decided and a made-up token (422
`session.reset_not_redeemable`); and the turn of the second reset again, on
its session already closed, with a made-up token (404). Nothing was typed:
the terminal's output held as many `/clear` echoes after them as before. An
order sent while one of those waited was refused (`another clear is
waiting`), the limit stated below. The person quit with `/exit`, status 0,
and the launcher removed its directory. The files of the person's own
Mycelium state changed during the run only for the person's live sessions
on the machine: none named the scratch project, its sessions or its paths.

## Consequences

- In an authorized project, half the sessions started under the launcher
  are cleared after a turn that committed or delivered a task with nothing
  failing, once their handoff is on the server and the person is not typing,
  and the next conversation starts on its own in the same terminal, takes
  the task back within seconds, and asks the person the question the old
  conversation would have asked.
- The page shows the old session closed and a new one opened in its place,
  and a successor no prompt has reached as waiting for one. A reset leaves
  no message in the person's list: it is not a message.
- A person who wants the experiment starts Claude Code as `mycelium claude`
  (aliased as `claude`); one who does not is never reset. The relay is not
  needed for it.
- The experiment's outcome (rework on the commits after a boundary, per arm,
  read by the handbook's rework reader, after two weeks) decides whether the
  restart becomes a handbook rule. Nothing in this record reads it.

## Alternatives rejected

- **The rule marks a session ready for a reset and the person confirms.**
  Rejected by Angelo on 2026-12-12: it leaves the closing to him, which is
  the cost the task removes.
- **Compacting instead of restarting.** Measured above: it carries about 21k
  more tokens into every later call and writes a 17.7k summary.
- **Ending the process and starting a fresh `claude` in its tmux pane.** The
  first version of this record, built and run end to end; replaced for the
  reasons in §5: it loses the old command line, depends on the person's
  shell configuration to find `claude`, needs a kill escalation and needs
  tmux.
- **Queuing the reset in the inbox for the relay to carry out.** The second
  version, built and run end to end; replaced for the reasons in §5: the
  relay and the launcher guess from outside a moment the session's own
  `Stop` knows.
- **Typing `/clear` as soon as the `Stop` hook exits, with no registry
  call.** Another `Stop` hook, or a queued line, can keep the session busy
  past that exit; one call after it costs 0.1 to 0.2 s (§5).
- **`tmux send-keys /clear`.** Keystrokes sent from outside the terminal land
  on whatever the person is typing (ADR-0079); the launcher types only what
  it knows lands on an empty line of an idle session.
- **Carrying the handoff in the typed prompt.** The start context carries
  it, and nothing the server or the transcript says is ever typed; the
  prompt is a literal of the CLI that only starts the turn (§6).
- **An authorization kept on the machine** (a root list like the shadow's).
  The server acts on it when it closes a session and frees its leases, and a
  file any process of the user can write would let a model with a shell
  authorize its own sessions' resets.
- **Assigning the arm per project.** Confounds the arm with the project's own
  rework rate; see §2.
- **Injecting the instruction at `UserPromptSubmit`.** The person has
  already written the next prompt; see §3.
- **Reading a failure from the shadow's mark.** The mark is written by an
  asynchronous hook and can arrive after `Stop`; the transcript is already
  written when `Stop` fires.
- **Keeping the old session's lease for the next conversation on the
  server.** It would make a closed worker hold a live lease, which
  ADR-0063's possession rules do not admit, to close the window below. Not
  done without a decision on possession itself.

## What this does not cover

- **The window between the close and the re-take.** Accepting the successor
  frees the task; the next conversation takes it back at its first turn,
  which the launcher starts (7.4 seconds in the run above). Another worker
  that takes the task in between holds it, and the agent says so instead of
  working on it. A successor whose prompt could not be typed takes it back
  only when the person writes to it, and the page says it waits.
- **A succession refused after `/clear` was typed** (the project revoked
  meanwhile, as in the run above, or no `SessionStart` within the bound).
  The old conversation has ended (its `SessionEnd` closed its session), and
  the server accepts no successor, so the old worker keeps its leases until
  they lapse or the person frees them, while the new conversation goes on as
  an ordinary session. Only a reset missed before typing (busy, the person
  typing, a line submitted) leaves the old conversation itself in place.
- **A queued line submitted within a millisecond of the turn's first
  record**, which the launcher cannot tell from the Enter that began the
  turn (§5).
- **A turn that starts without a keystroke just before the Enter.** A
  message the relay delivers, or a background task that wakes the session,
  starts a turn the launcher does not see in the keys. The launcher asks the
  registry after the redemption and again before the Enter, and types
  nothing on an answer that is not `idle`; what is left is a turn that
  starts while that last question is being answered, or after, and before
  the Enter reaches Claude Code. The window runs from the start of that
  question to the Enter: one registry call and the launcher's next look at
  its answer (10 milliseconds while it waits for one). Measured in the runs
  above (2026-12-13): 0.229 s for `/clear`, 0.203 s for the successor's
  prompt, so the registry call took about 0.2 s there, twice the 0.1 s of
  the earlier runs. What Claude Code does with a `/clear` line typed into a
  turn that began in that window is not measured.
- **The turn's start is the hook's reading.** The server keeps what the
  `Stop` hook read from the transcript, on the machine's clock, and returns
  it on the redemption; the launcher compares its own Enters with it. A
  process holding the CLI's credential could have the server decide a reset
  with a start of its choosing, but only where the server would decide the
  reset anyway (the handoff written, arm B, an authorized project), and the
  worst it can do is the reset itself.
- **An order nobody decided can keep the real one out while it waits.**
  While an order waits a second is refused. So a process of the person that
  sends an order of its making during the turn (the session's own model,
  through its shell) has the `Stop` hook's real order refused, and that
  reset is recorded as missed, with the launcher's reason: nothing is
  typed, the conversation goes on. That gives the model no power it lacks
  already, since it can decline any reset by not writing the handoff; it
  can never make the launcher type on an order the server did not decide.
- **Whether the handoff is a good one.** The server verifies that a write on
  the work note by this session exists after the boundary, not what it says.
- **`HEAD` in another directory.** A session that commits in a worktree other
  than its own directory moves no reflog the hook reads; only a delivered
  task makes that turn a boundary.
- **The project as a name.** Two repositories with the same directory name
  are one project for the authorization (ADR-0078 §1 keeps paths off the
  server).
- **What the launcher cannot see of the input line.** It counts keys, not
  the line: a line emptied with deletions still counts as not empty until
  the next Enter, so such a reset waits and is missed.
- **Sessions not under the launcher, and hosts other than Claude Code**,
  which are never reset.
- **The released CLI.** Its hooks send no boundary: a machine takes part
  only once it runs this CLI with `install-hooks --apply`, and its sessions
  under `mycelium claude`.
- **A Claude Code that changes what `/clear` does.** The mechanism rests on
  the two hooks measured on 2.1.346 (§5); a version that stops firing
  `SessionStart` with source `clear` makes every reset fail, visibly, and
  clears nothing it should not.
