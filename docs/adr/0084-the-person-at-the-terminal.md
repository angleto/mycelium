# ADR-0084: The person at the terminal acts as themselves, and an agent stays an agent

Status: Accepted (2026-11-27; Angelo asked for it, chose this design
from the analysis in note 7471caa2, project mycelium, and approved it)
Relates to: ADR-0072 (the caller classes), ADR-0083 (an agent's time runs
beside the person's), ADR-0078 and ADR-0079 (the hooks and the relay that
call with the CLI's credential).

This record decides how the CLI tells the person typing in a terminal from
an agent running the same command. The person unlocks a terminal with their
password and second factor. Commands typed in that terminal's shell act as
the person, through a short session the server bounds. Every other process
acts with the agent token, as today.

## Context

Angelo, 2026-11-27: "un agente deve agire da agente, ma io sono io che
operi sul terminale o che operi sulla UI web". ADR-0083 makes every caller
but a person run parallel timers that cannot touch the person's, and the
CLI is not a person, so his `mycelium timer` would stop working.

Measured on 2.4 at e141e5ef:

| what | measured |
|---|---|
| the CLI's credential | one agent token, scope `cli`, 365 days, minted by `mycelium auth login` from password and TOTP, in `~/.config/mycelium/credentials.toml` |
| who else calls with it | the session hooks and the relay (ADR-0078, ADR-0079), and any agent that runs `mycelium` |
| what reads the caller class | 25 checks in 10 services: protected notes, task leases, the owner's exemptions, messages to a session, the work digest; and ADR-0083's timers |
| a Claude Code agent's shell | stdin and stdout are not TTYs; `/dev/tty` fails with ENXIO; `ps -o tty` prints `?` |
| commands in an interactive zsh, driven through a pty | typed, piped (`| cat`) and in `$(...)`: parent is the shell, same session, a controlling terminal |
| the same, one process removed | under `sh -c`, or a child of a program started from the shell (a harness): same session and terminal, parent is not the shell |
| the same, started in a new session | no controlling terminal |
| a web session | access JWT 1 h; refresh rotating, each row 90 days from its rotation, so it slides without end |
| typing into another terminal (`TIOCSTI`) | disabled on this kernel (`dev.tty.legacy_tiocsti = 0`) |
| the installed `mycelium` | a Python script with its own shebang, so a typed command's process is the CLI itself, child of the shell |
| a refresh token presented twice | the family is revoked as a theft (`refresh_session`) |
| Angelo's tmux, 2026-11-27 | 27 panes: 17 running Claude Code, 10 running zsh |

Every file the person can read an agent running as the same OS user can
read. No file and no header proves a person is present to a process that
sets out to pretend. A second factor the agent does not hold does, and so
does an OS that keeps the agent from the file. What a file can do is keep
apart a person and an agent that is not pretending: a model calling a
default tool, a hook, a harness running commands. That is the case that
happens.

## Decision

### 1. A terminal is unlocked by the person, and the server bounds it

`mycelium auth unlock` asks for the password and, when the account has one,
the TOTP code. The server answers with an ordinary person session, the
web's caller class, as a refresh family with a deadline of its own,
`terminal_session_max_seconds` (12 h from the unlock). No refresh row and no
access token outlives it. The deadline is the server's: a copy of the file
is worth no more than what is left of it. `mycelium auth lock` revokes the
family and its access token. The web's sliding 90 days are not reused.

There is no idle limit. Against an agent that holds the file it is no
bound, since a refresh keeps the session alive. Against one that does not,
the shell check of section 2 already holds. It would only cost the person
an unlock after every pause.

The CLI refreshes under a lock on the session file. A refresh row is
single-use, and presenting it twice revokes the family as a theft
(`refresh_session`). Two commands started together in one shell (`a & b`)
would otherwise lock the person out.

### 2. The session belongs to the shell it was unlocked in

The CLI stores the session in a file of its own, apart from the agent
token, keyed by the shell it was unlocked from: the unlocking process's
parent and its session id. A command uses it only when all three hold:

- it has a controlling terminal;
- its session id is the stored one;
- its parent is the stored shell.

Everything else uses the agent token: a process with no terminal, a child
of anything but that shell (a harness, `sh -c`, a hook), another pane.
A file past its deadline is removed by the next command in its shell, and by the next unlock in any.

So each shell is unlocked on its own: one unlock per pane, where the person
times or acts. One unlock for the whole machine would also cover a
harness's own shell in a pty, which leads its session and has a terminal
like the person's.

What the shell's own child is, measured: what the person types, including
pipes and command substitution. A harness started from the unlocked shell
runs its commands one process further down, so they are the agent.

### 3. What stays as it is

The agent token, its scope, the hooks, the relay, and every check that
reads the caller class. ADR-0083 holds as written: the person's timer is
driven from the web or from an unlocked terminal; an agent's needs its
worker. `mycelium auth status` says which of the two a command in this
shell would use, and until when.

## Phases

- **A.** The family deadline on the server (`refresh_tokens` gains it,
  null for the web's families), `POST /auth/login` and `/auth/login-mfa`
  accepting a terminal session, `unlock`, `lock`, `status`, and the choice
  and the locked refresh in the CLI's client. Tests against Postgres: no
  refresh and no access token survives the family deadline; lock revokes
  it. CLI tests in a real pty: typed and piped commands are the person, a
  child of a child and a process in a new session are the agent (recorded
  failing first); two commands started together refresh once and the
  session survives.
- **B.** ADR-0083 phase A, on top of A.

## Alternatives rejected

- **The CLI's token as a person.** Every agent on the machine becomes the
  person for the 25 checks.
- **A header saying a person is typing.** The server cannot check it, and
  any caller can send it.
- **Any interactive terminal, without the shell.** A harness started in the
  person's terminal shares its session and its terminal (measured); only
  the parent tells them apart.
- **A second factor on each act reserved to the person.** Nothing on disk
  at all, at the cost of a TOTP on each timer start and stop.
- **Confirming CLI acts in the web.** The CLI would need an open browser
  for the acts it exists to do without one.

## What this does not cover

- **Asking an agent to act for the person.** "Stop my timer", written to
  Claude Code in one of its panes, reaches the server as a call a model
  chose, from the agent's credential. It is the person's words turned into
  calls, as over Telegram (the mediated class of ADR-0072), and not the
  person at the terminal. It works today only because an agent can stop
  the person's timer, which ADR-0083 forbids. The remedy is a confirmation
  through a channel the model does not write (task 04d8b905), not this
  record.
- **An agent that reads the session file and calls the API itself.** The
  boundary for that is the OS: a sandbox that denies the read of the
  session directory, or agents under another user. The deadline bounds
  the window; the agent token already allows that agent everything else.
- **Commands run by a wrapper** (`uv run mycelium`, a script the person
  wrote, a `!` command typed into a Claude Code prompt): the parent is the
  wrapper, so they act as the agent.
- **Windows**, where the CLI finds no controlling terminal: it always acts
  as the agent there.
- **A harness typing into the person's own pane** (tmux `send-keys`): that
  is typing, and indistinguishable from the person.
