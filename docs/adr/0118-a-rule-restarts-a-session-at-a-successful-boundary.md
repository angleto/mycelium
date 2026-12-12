# ADR-0118: A rule restarts a session at a successful boundary, in projects the person authorized, as an experiment

Status: Proposed (2026-12-12; the policy was decided by Angelo in task
ae1d48d1, project mycelium, on the analysis in note 522daf83, project
engineering-handbook; the mechanism below is this record's and is not yet
accepted. Revised the same day: a reset is a `/clear` typed by the launcher
that owns the session's terminal, no longer a restart of the process in
tmux; §5 says why). Follows [ADR-0081](0081-a-reset-is-recommended-in-the-shadow-before-it-is-decided.md)
and supersedes nothing of it. Extends who may close a session, which
[ADR-0078](0078-a-session-is-what-a-person-steers.md) and
[ADR-0079](0079-a-person-writes-to-a-session-through-its-inbox.md) (their
amendments of 2026-12-08) gave to the opening credential and to the person
who opened it. Relates to [ADR-0063](0063-possession-is-not-state.md)
(possession), [ADR-0115](0115-every-write-by-a-model-names-its-worker.md)
(the worker stamped on every write, which is how a handoff is verified) and
[ADR-0080](0080-a-session-the-machine-lost-is-reopened-by-its-id.md) (a
session stays resumable by its id).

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
only through its inbox (ADR-0079): a message of its own kind, claimed by the
session's relay, which carries it out and reports what happened.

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
again when the reset is queued and again when the relay claims it.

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

The hook then calls `sessions.reset_step`, which re-checks on the server what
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

### 4. No close without a handoff on the server, and none after a failure

At the second `Stop` of the boundary the hook calls `sessions.reset_step`
again. The server queues the reset only when every one of these holds, and
otherwise answers why it did not:

- the session is open, opened by this credential, in an authorized project
  and in arm `B`;
- the hook reports no failure in the turn; a failure closes the boundary;
- a boundary is open, and no turn of the session began after it;
- **the handoff exists**: a write on a part of the boundary task's work note
  (its `artifact` note, ADR-0029), attributed by the database to a worker of
  this session (ADR-0115, `attribution.writes_by_workers`) after the boundary
  opened. What the session says about its handoff is not read.

The reset is then a message of kind `reset` in the session's inbox, with an
empty body, authored as the person whose authorization it acts on.

### 5. The launcher types `/clear`; nothing is killed

A reset does not end the host's process. The session runs under
`mycelium claude`, a launcher that starts Claude Code on a pseudo-terminal
of its own and passes everything through to the real one: keystrokes,
output, window resizes, signals, and the exit status. The person aliases it
as `claude`. To reset, the relay asks the launcher, over a socket in a
directory only the person can open, to type `/clear` and Enter into the
session. `/clear` is Claude Code's own way to end a conversation and start
the next in the same process: measured on 2.1.346, typed in a terminal, it
fires `SessionEnd` with reason `clear` for the old session id and, within
a second, `SessionStart` with source `clear` under a new one (the person's
own shadow log has three such pairs, 2026-12-08 and 2026-12-12; the
end-to-end run below has six more).

The launcher types only when both of these hold, and otherwise waits:

- **the turn has ended**: the host's registry (`claude agents --json`) lists
  the process as `idle`, asked every second while the order waits. Only an
  answer to a query begun after the order began counts: a session idle
  during an earlier order may be busy now. `busy`
  is a turn still running (the reset is queued by the `Stop` hook of the
  turn it follows, which may still be finishing), `waiting` a permission or
  a question;
- **the person's input line is empty**: every byte the person types passes
  through the launcher, which counts the line empty at the start and after
  an Enter with nothing typed after it, and not empty after any other key,
  including those that leave no text. It cannot see the line, only the
  keys, and a line it is not sure of is not empty;
- **the conversation is still the one the reset names**: the relay claims
  the reset for the session it read the process to be in, and passes that
  session and the moment it read it to the launcher, never reading it
  again. A line the person submits from that moment on (their own
  `/clear`, or a prompt) voids the order: the conversation it names may be
  gone, or a turn may have begun.

Between `/clear` and its Enter the launcher waits 0.3 seconds, for Claude
Code's input to take the command whole; keys the person types in that
window are held, and passed on after the Enter, to the next conversation.
An order not typed within 30 seconds is answered with the reason ("the
person was typing", or what the registry listed), and the relay records the
reset `failed` with it. A session not started under the launcher is
refused the reset, with a reason that names the launcher, and the boundary
hook does not ask it for a handoff at all (§3): nothing could type `/clear`
into it.

Once `/clear` is typed, the relay waits up to 15 seconds for the new
conversation's `SessionStart` to say whether the server accepted it as the
successor (§6), through a file in the launcher's directory. Accepted, the
reset is done, and the relay reports it so; refused, or no start within the
bound, the relay reports `failed` with the reason, and the server then
accepts no successor for it. The relay never reports a reset delivered on
its own word: the server ignores a `delivered` for a reset (below).

The close of the old session is the server's, done when it accepts the
successor, through the same `close_on_request` a person's close from the
page uses: the reset message becomes `delivered`, the old session is closed
if its own `SessionEnd(clear)` has not closed it already, and its workers
are closed and what they held is freed, logged as the rule's act on the
person's authorization (`asked_by: rule`). The successor opening is the
proof that the reset happened, and it is the only one: a relay that claims
a reset delivered without it changes nothing.

A person's close keeps its own path (ADR-0079's amendment): `SIGTERM`, then,
for a session in a tmux pane, `tmux kill-pane` after ten seconds, then
`SIGKILL`. `kill-pane` stays there, and only there: a reset kills nothing.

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
Mycelium session the reset ends. The `SessionStart` hook that fires with
source `clear` in a process whose environment names a launcher takes that
record (it is deleted on reading, so no later `/clear` reads it again) and
opens its own session with `succeeds`. A `/clear` the person types finds no
record and succeeds nothing; a start that is not a `clear` never reads it.

The server accepts the succession only for a session this credential
opened, whose reset is claimed by its relay (being carried out) or already
delivered, and that has no successor yet; a reset reported `failed` accepts
none. The new session inherits arm `B`, and accepting it delivers the reset
and closes the old one (§5). The answer names the task and its work note,
and the hook tells the relay what the server answered.

The handoff reaches the new conversation through the `SessionStart` hook's
`additionalContext`: the agent is told to open its worker with this
session's join key, take the task back with `task_lease_acquire` when the old
session held it, read the handoff in the work note, ask the person the
question it records, if any, and go no further without their answer. A
`task.lease.held_by_other` means someone took it in between: the agent says
so and does not work on it.

A cleared conversation does nothing until a prompt reaches it, so the
launcher types one. The hook writes the server's answer in the launcher's
directory, and once it names an accepted successor of the clear the
launcher typed, the launcher types the literal "Continue from the handoff."
and Enter, under the guards of `/clear` (§5): the session listed `idle`, the
person's input line empty, no line submitted by the person since the
launcher's own `/clear` (a person who wrote to the new conversation first is
not prompted over), keys typed between the text and its Enter held and
passed on after it. The prompt only starts the turn; what to do is in
the start context. It is typed only after a clear the launcher typed itself:
after a `/clear` the person types the launcher has no order and reads
nothing, and a refused succession, or none within 20 seconds, is not
prompted. A prompt not typed within the order's bound (30 seconds) is not
retried: the reset stays delivered, the launcher records it in the reset
shadow with the reason, and the sessions page marks the successor as
waiting for a prompt, which it reads from the server's own record of turns
(a successor no prompt has reached), not from the machine's word.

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
after the session is opened, so it carries the arm the server drew. Four
events are added: `boundary` (the handoff was asked for), `reset` (the reset
was queued; it names the Mycelium session it ends), `successor` (written by
the new conversation's start: the session it succeeds, and whether the
server accepted the succession) and `successor_prompt` (written by the
launcher: whether it typed the successor's prompt, and why not). What follows a prompt is `reset` when the session
ended by one, although the old session's `SessionEnd` reads `clear`: the
`reset` record comes first. `mycelium session reset-shadow summary` prints
its table once per arm, and above them the resets queued, how many a
successor took over, how many have none, and how many successors wait for
a prompt.

A reset with no successor is the state the experiment must not hide. The
relay records each one on the server with its reason (also visible on the
sessions page), and the shadow, which sees both ends on the machine, counts
it. A session not under the launcher is never reset, and the shadow keeps
recording it as before.

The shadow keeps its own three switches (ADR-0081). The boundary rule does
not depend on them: it acts in arm `B` of an authorized project whether or
not the shadow records, and a project whose shadow is off is not measured.

## The end-to-end runs, 2026-12-12

Both ran on this machine with Claude Code 2.1.346, interactive, against
the API of this branch on 127.0.0.1 and a disposable database. The CLI's
configuration and state were in a scratch directory (`MYCELIUM_CONFIG_DIR`,
`MYCELIUM_STATE_DIR`); `claude` was started with
`--setting-sources project,local` and only the local MCP server, so neither
the person's own hooks nor the production server took part. The scratch
project was a git repository whose `.claude/settings.json` installed this
branch's hooks as `install-hooks --relay` writes them; the project was
authorized through the REST surface by a person signed up on the local
server, and a task was created for each run. The person accepted Claude
Code's trust prompt for the folder once, by hand. Before and after each run
the files of the person's own Mycelium state and configuration were hashed:
the runs changed none.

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

**The launcher.** `mycelium claude` ran on a pseudo-terminal owned by a
small driver in a systemd user scope of its own, no tmux. In arm `A` a
`/clear` typed by the person fired `SessionEnd` (`clear`) and, within a
second, `SessionStart` (`clear`, new id), which opened a new session that
drew its arm again; five clears drew `A`, `A`, `A`, `A`, `B`.

A reset that succeeds (old session `1d0e1232`, task `dbe64d85`, times UTC):

| time | what happened |
|---|---|
| 11:58:17 | the person's prompt: open the worker, take the task, commit a line |
| 11:58:22 | `task_lease_acquire` by the session's worker |
| 11:58:29 | `Stop`: the boundary hook blocked once; boundary opened, task held |
| 11:58:41 | second `Stop`: the handoff was on the work note; the reset was queued |
| 11:58:45 | the launcher typed `/clear`; `SessionEnd` (`clear`) closed `1d0e1232`; `SessionStart` (`clear`) fired under a new id |
| 11:58:46 | the server accepted the successor `d3ec0fa8` (arm `B`, `succeeds = 1d0e1232`): the reset `delivered`, the old worker closed, its lease released |
| 11:59:14 | at the person's next prompt ("Go on."), the agent opened its worker with the new join key, took the lease back and read the handoff; it then asked the person how to go on, having noticed that the commit did not match the task's title |

That run predates the successor's prompt (§6): the lease was free for 28
seconds, until the person wrote. The same reset with the prompt (old session
`99a76924`, task `42e00cf3`, times UTC, from the server's rows and the shadow):

| time | what happened |
|---|---|
| 12:54:55.2 | the reset was queued, after the handoff |
| 12:55:00.1 | the launcher's `/clear`: `SessionEnd` (`clear`) closed `99a76924` |
| 12:55:00.9-01.0 | the server accepted the successor `776c7604` (arm `B`): the reset `delivered`, the old lease released, the old worker closed |
| 12:55:01 | the launcher typed "Continue from the handoff." (shadow `successor_prompt`, typed) |
| 12:55:02.6 | the successor's first turn began with that prompt; no person wrote anything |
| 12:55:05.6 | `worker_open` with the new join key |
| 12:55:07.7 | `task_lease_acquire`: the lease taken back, 6.7 seconds after it was released |

The agent then checked the commit against the handoff, found no question
recorded, and stopped, as its start context asks. The shadow's
`session_start` record of every session in this run carried its arm.

A reset whose successor never starts (old session `69fd453d`, task
`2a0fc45e`): the project's `SessionStart` hook was given the matcher
`startup|resume|compact`, so a `/clear` runs no start hook. The reset was
queued at 12:00:39; the launcher typed `/clear` at 12:00:41; at 12:00:56 the
relay recorded it `failed`: "/clear was typed but no new conversation
opened as the successor within 15 s". No successor exists, the worker was not
closed and the lease stayed with it, and the launcher and the Claude Code
process went on. The old session's row was closed at 12:00:41, by its own
`SessionEnd` (`clear`): once `/clear` is typed, the old conversation has
ended whatever happens next (see the limits).

The person quit each session with `/exit`; the launcher passed Claude
Code's exit status through (0) and removed its directory.

## Consequences

- In an authorized project, half the sessions started under the launcher
  are cleared after a turn that committed or delivered a task with nothing
  failing, once their handoff is on the server and the person is not typing,
  and the next conversation starts on its own in the same terminal, takes
  the task back within seconds, and asks the person the question the old
  conversation would have asked.
- The page shows the old session closed and a new one opened in its place;
  the person's messages list shows the reset with its state, and a reset not
  carried out with its reason.
- A person who wants the experiment starts Claude Code as `mycelium claude`
  (aliased as `claude`); one who does not is never reset.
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
  which the launcher starts (6.7 seconds in the run above). Another worker
  that takes the task in between holds it, and the agent says so instead of
  working on it. A successor whose prompt could not be typed takes it back
  only when the person writes to it, and the page says it waits.
- **A reset that fails after `/clear` was typed.** The old conversation has
  ended (its `SessionEnd` closed its session), and the server accepts no
  successor, so the old worker keeps its leases until they lapse or the
  person frees them, while the new conversation goes on as an ordinary
  session. Only a reset refused before typing (busy, the person typing, no
  launcher) leaves the old conversation itself in place.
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
  the next Enter, so such a reset waits and may fail.
- **Sessions not under the launcher, and hosts other than Claude Code**,
  which are never reset.
- **The released CLI.** Its relay does not claim resets and its hooks send no
  boundary: a machine takes part only once it runs this CLI with
  `install-hooks --apply`, and its sessions under `mycelium claude`.
- **A Claude Code that changes what `/clear` does.** The mechanism rests on
  the two hooks measured on 2.1.346 (§5); a version that stops firing
  `SessionStart` with source `clear` makes every reset fail, visibly, and
  clears nothing it should not.
