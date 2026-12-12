# ADR-0118: A rule restarts a session at a successful boundary, in projects the person authorized, as an experiment

Status: Proposed (2026-12-12; the policy was decided by Angelo in task
ae1d48d1, project mycelium, on the analysis in note 522daf83, project
engineering-handbook; the mechanism below is this record's and is not yet
accepted). Follows [ADR-0081](0081-a-reset-is-recommended-in-the-shadow-before-it-is-decided.md)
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
session and start a fresh one in its place: the boundary it waits for, the
handoff that must exist on the server before anything is closed, the one
close path it uses, how the fresh session takes back what the old one held,
who allows it and where, how sessions are split into the two arms of the
experiment that decides whether it stays, and what it does not cover.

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
for a hook output field that would: none). And the one way Mycelium ends a
session from outside is the close of ADR-0079's amendment: a message of its
own kind in the session's inbox, carried out by the relay, which ends the
host's process and reports it, after which the server closes the session and
frees what its workers held.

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
- **the session runs in tmux**: the fresh one has nowhere to start otherwise
  (§6).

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

### 5. One close path

The relay claims a `reset` like any message; a relay released before resets
existed does not list the kind and is never handed one (ADR-0079, the claim's
`kinds`). The server hands it out only while the project is still authorized
and no turn has begun since it was queued; otherwise it is recorded as
`not_delivered` with the reason.

Before ending anything the relay asks the host's registry
(`claude agents --json`) for the session's process: only `idle` is a session
that waits for its person with nothing on screen. The reset is queued by the
`Stop` hook of the turn it follows, which may still be finishing when the
relay claims it, so the relay asks again for up to ten seconds. A session
still `busy` or `waiting` (a permission, a question) after that is reported
as `failed` and nothing is signalled. A session not in tmux is refused the
same way.

Then the relay ends the process through the same function a person's close
uses, in the order a reset needs: it starts the fresh session in the pane
first (§6), and `respawn-pane -k` itself ends what runs there, the old
session with it, as closing a terminal would. Nothing is signalled before:
a respawn that tmux refuses has touched nothing, and the old session goes on
in its pane. The pane is never killed, since a killed pane has nowhere for
the fresh session to start. The relay confirms the old process is gone,
with `SIGKILL` as the last resort after ten seconds. A person's close keeps
its own order: `SIGTERM`, the pane after ten seconds, `SIGKILL`.

The relay reports `delivered` only once the fresh session has been started
and the old process is gone; a respawn that tmux refuses is reported
`failed` with tmux's reason. On `delivered` the server closes the session
and its workers exactly as for a person's close, freeing what they held,
and logs it as the rule's act on the person's authorization (`asked_by:
rule`); on `failed` it closes nothing and accepts no successor, and the
failure shows beside the session on the sessions page as the person's other
messages do.

There is no second kill path and no keystroke is typed into the pane: the
ADR-0079 rejection of `tmux send-keys` holds, and `/clear` typed into a pane
would hit whatever the pane shows.

### 6. The fresh session, in the same window, takes back what the old one held

The relay starts the fresh session in the same pane: `tmux respawn-pane -k
-t <pane> -c <directory> -e MYCELIUM_RESET_SUCCEEDS=<old session id> -e
MYCELIUM_RESET_PROMPT=<prompt> $SHELL -ic 'claude "$MYCELIUM_RESET_PROMPT";
unset ...; exec "$SHELL"'`. `-k` ends what runs in the pane, the old
session with it (§5). The person's shell, interactive, finds `claude` where the person's own
shell does, and stays as the pane's shell once the session ends. The prompt
is a literal of the CLI and travels, like the old session's id, as an
environment variable, never as shell syntax; nothing the server or the
transcript says reaches the command line.

The fresh session's `SessionStart` (source `startup`) opens its own session
with `succeeds`. The server accepts it only for a session this credential
opened, closed by a delivered reset, with no successor yet; the new session
inherits arm `B` and the answer names the task and its work note. The agent
is told, in its start context: open the worker with this session's join key,
take the task back with `task_lease_acquire` when the old session held it,
read the handoff in the work note, ask the person again the question it
records, and go no further without them. A `task.lease.held_by_other` means
someone took it in between: the agent says so and does not work on it.

The old session stays resumable by its id (`claude --resume`), as any ended
session is; its state file is deleted by the relay, because it did not end
by accident.

### 7. The shadow records the arm, and the summary splits by it

Every record of the reset shadow carries `arm` (`A`, `B`, or null outside the
experiment), read from the hooks' state file. Three events are added:
`boundary` (the handoff was asked for), `reset` (the reset was queued; it
names the Mycelium session it ends) and `successor` (written by the fresh
session's start: the session it succeeds, and whether the server accepted
the succession). What follows a prompt is `reset` when the session ended by
one. `mycelium session reset-shadow summary` prints its table once per arm,
and above them the resets queued, how many a fresh session took over, and
how many have no successor.

A reset with no successor is the state the experiment must not hide: the
relay refused it or tmux did (also visible on the sessions page, §5), or the
relay delivered it and the fresh `claude` never opened its session (it did
not start, or its start hook failed, or the server refused the succession).
The server cannot tell the last case from a successor still starting, and
the relay cannot see it at all; the shadow, which sees both ends, counts it.

The shadow keeps its own three switches (ADR-0081). The boundary rule does
not depend on them: it acts in arm `B` of an authorized project whether or
not the shadow records, and a project whose shadow is off is not measured.

## The end-to-end run, 2026-12-12

Run on this machine with Claude Code 2.1.346, interactive (not `-p`), in a
tmux server of its own (`tmux -L myce2e`, started in a systemd user scope),
against the API of this branch on 127.0.0.1 and a disposable database. The
CLI's configuration and state were in a scratch directory
(`MYCELIUM_CONFIG_DIR`, `MYCELIUM_STATE_DIR`); `claude` was started with
`--setting-sources project,local` and only the local MCP server, so neither
the person's own hooks nor the production server took part. The scratch
project was a git repository whose `.claude/settings.json` installed this
branch's hooks as `install-hooks --relay` writes them; the project was
authorized through the REST surface by a person signed up on the local
server, and a task was created for each run. The person accepted Claude
Code's trust prompt for the folder once, by hand.

**Arms.** Ten sessions were opened in the project: nine drew an arm (five
`A`, four `B`) and one inherited `B` as a successor. In arm `A`
the boundary hook ran in 109 ms and called nothing: no instruction, no step.

**A reset that succeeds** (session `13e14116`, task `b8f7f138`, times UTC):

| time | what happened |
|---|---|
| 11:25:06-09 | `worker_open` with the join key, `task_lease_acquire`, `git commit` |
| 11:25:12 | `Stop`: the boundary hook blocked once, with the instruction (`hook_blocking_error`); boundary opened, cause `head_moved`, task held |
| 11:25:16-20 | the agent called `get_or_create_task_note` and `add_note_part` ("Handoff") with its `worker_id` |
| 11:25:22 | second `Stop` (`stop_hook_active`): not blocked; the server found the handoff and queued the reset (hook 333 ms) |
| 11:25:23 | the relay claimed it, the old session was closed, its lease released (`explicit`) |
| 11:25:24 | the fresh `claude` opened in the same pane: session `1e68d1f8`, arm `B`, `succeeds = 13e14116` |
| 11:25:28-31 | the successor called `worker_open` with its new join key, `list_note_parts` on the work note, `task_lease_acquire` (lease taken), `get_note_part`; it reported the handoff and that no question was recorded |

**A reset that tmux refuses** (session `b2645ba2`, task `cab7ea2d`): a
`tmux` first on the relay's PATH refused `respawn-pane` and passed every
other command to the real one. The boundary opened at 11:30:14 and the
reset was queued at 11:30:21; the message was recorded `failed` with "tmux
could not start the fresh session: e2e: respawn refused"; the session was
not closed, the lease stayed with its worker, and the old `claude` process
was still running afterwards. The shadow recorded `boundary` and `reset`
(naming the ended session), and `reset-shadow summary` printed "resets
queued: 1; taken over by a fresh session: 0; with no successor: 1".

**What the run corrected.**
- The first version of §5 sent `SIGTERM` before the respawn. With a real
  Claude Code, which exits on `SIGTERM`, a refused respawn would have left
  the pane with no session; the order is now respawn first.
- The relay starts the fresh session with `$SHELL -ic`, and Claude Code
  hands its hooks the person's login shell (`SHELL=/bin/zsh` here) whatever
  the terminal's shell was. The person's shell configuration therefore
  decides which `claude` the fresh session runs; that is intended for a
  person, and the run isolated it with an empty `ZDOTDIR`. In the one run
  where it was not isolated, the fresh session loaded a second set of hooks;
  two `SessionStart` hooks opened the same host session at once, one got a
  database unique violation (HTTP 500) and the other, which sends no
  `succeeds`, created the row: no succession was recorded. With one set of
  hooks this race does not arise, but the server answering 500 to two
  concurrent openings of one host session is a defect of its own, recorded
  as open.
- The shadow's `session_start` record carries no arm: it is written before
  the hook opens the session. The summary reads a session's arm from its
  later records.

## Consequences

- In an authorized project, half the sessions restart after a turn that
  committed or delivered a task with nothing failing, once their handoff is
  on the server, and wait in the same window for the person with the
  question the old one would have asked.
- The page shows the old session closed and a new one opened in its place;
  the person's messages list shows the reset with its state.
- The experiment's outcome (rework on the commits after a boundary, per arm,
  read by the handbook's rework reader, after two weeks) decides whether the
  restart becomes a handbook rule. Nothing in this record reads it.

## Alternatives rejected

- **The rule marks a session ready for a reset and the person confirms.**
  Rejected by Angelo on 2026-12-12: it leaves the closing to him, which is
  the cost the task removes.
- **Compacting instead of restarting.** Measured above: it carries about 21k
  more tokens into every later call and writes a 17.7k summary.
- **`tmux send-keys /clear`, or a kill path of the boundary rule's own.** One
  close path exists and frees the leases; a second would be a second
  definition of what ending a session means, and keystrokes land on whatever
  the pane shows (ADR-0079).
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
- **Keeping the old session's lease for the fresh one on the server.** It
  would make a closed worker hold a live lease, which ADR-0063's possession
  rules do not admit, to close a window of seconds (see below). Not done
  without a decision on possession itself.

## What this does not cover

- **The window between the close and the re-take.** The close frees the
  task; the fresh session takes it back seconds later. Another worker that
  takes it in between holds it, and the fresh session says so instead of
  working on it. Not measured end to end.
- **Whether the handoff is a good one.** The server verifies that a write on
  the work note by this session exists after the boundary, not what it says.
- **`HEAD` in another directory.** A session that commits in a worktree other
  than its own directory moves no reflog the hook reads; only a delivered
  task makes that turn a boundary.
- **The project as a name.** Two repositories with the same directory name
  are one project for the authorization (ADR-0078 §1 keeps paths off the
  server).
- **How the old session was started.** The fresh one runs `claude` with the
  person's settings and no flags: a model or a permission mode given on the
  old command line is not carried over.
- **A prompt typed in the last second.** The registry is read just before
  `SIGTERM`; a prompt typed between that read and the signal is lost with the
  process, as it would be on a close from the page.
- **Sessions not in tmux, and hosts other than Claude Code**, which have no
  boundary hook and no restart.
- **The released CLI.** Its relay does not claim resets and its hooks send no
  boundary: a machine takes part only once it runs this CLI with
  `install-hooks --apply`.
- **The end-to-end run with tmux as the only owner of the terminal.** The
  run below used a tmux server of its own; a person's tmux, with its own
  configuration and other panes, was not exercised.
- **A successor counted only where the shadow records.** A reset with no
  successor is counted by the shadow (§7); on a machine or in a project
  whose shadow is off, a delivered reset whose fresh session never opened is
  seen by nobody.
