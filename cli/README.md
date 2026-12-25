# mycelium-cli

A keyboard-first terminal client for [Mycelium](https://github.com/angleto/mycelium):
tasks, notes, time tracking, calendar — driven from tmux/Neovim without a
browser.

## Install

```sh
# macOS / Linuxbrew
brew install angleto/mycelium/mycelium-cli

# From this monorepo
uv sync --all-packages && uv run mycelium --help
```

Optional runtime: `sox` (or `ffmpeg`) for `mycelium note voice`.

Every command has help under `-h`, and `mycelium help <command>` prints the
same thing (`mycelium help task edit`).

## First login

```sh
mycelium auth login --base-url https://mycelium.xeno.garden
```

This trades email/password (+ TOTP if configured) for a long-lived
agent token (PAT, `mycelium_at_…`) stored at
`~/.config/mycelium/credentials.toml` with mode 0600.

```sh
mycelium auth status     # whether the API answers and accepts the saved credential
mycelium doctor          # the same, and the hooks, the relay, the versions: what to do about each
mycelium auth whoami     # show identity behind the saved PAT
mycelium auth whoami --project NAME   # what a session on it is told at its start
mycelium auth logout     # forget + server-side revoke
```

That token is readable by every process you run, agents included, so the
server treats the CLI as an agent: it moves a task only while holding it,
and it holds it as a *worker*, one per shell. Open one before moving tasks:

```sh
eval "$(mycelium worker open --label term-1)"   # exports MYCELIUM_WORKER
mycelium task to a1b2 in_progress               # takes the task, then moves it
mycelium task take a1b2                         # holds it, and prints what it takes to work it
mycelium task handoff-write a1b2 --done "parser written" \
  --remaining "the REST surface" --outside "CI run 812::running::gh run view 812"
mycelium task to a1b2 verify                    # refused without the handoff above
mycelium task handoff a1b2                      # what the last worker left, outside the hub first
mycelium worker list                            # your open sessions
eval "$(mycelium worker close)"                 # gives back what it holds, unsets it
```

The worker lives in the shell, not in the profile: a profile is shared by
every terminal and agent on the machine, and one worker for all of them
would make them indistinguishable. A task moves to `done` from the CLI only
when another worker handed it over; your own work you hand over, and a
person closes it from the web app.

## When something is wrong

```sh
mycelium doctor          # one line per check, and under it what to do
mycelium doctor --json   # {"ok": ..., "checks": [{name, status, message, fix}]}
```

It checks:

- that the server is ready, that it accepts this profile's credential and in
  which workspace, and whether the CLI is the server's release;
- for each agent host found on this `PATH`, whether the hooks in the settings file
  `install-hooks` writes are the ones this CLI installs, run an executable
  that exists, and are not turned off there (`disableAllHooks`, Claude Code);
- whether each live session that accepts messages has its relay, whatever the
  hooks say now, and whether a new session will start one;
- what `hooks.log` says of the last 24 hours: how many errors, and which part
  wrote the last. The text of an error stays in the file.

It exits 1 when a check fails. A warning leaves the exit code at 0: it is
something that will stop working, a choice that may be yours, or a check that
could not look, which says `not checked` and never passes. Not checked are:

- the credential, when the server errs;
- the hooks, when one names `mycelium-hook` in a form of your own (a wrapper, a
  pipe), or when they are there and their host is not on this `PATH`;
- the relay, when such a hook is on `SessionStart`, or when a session runs in
  the background or its state file cannot be read.

It changes nothing, and has no option that does. It prints no token, and no
user or password an address holds: an address with an `@` after the server's
name may hold a password written without escaping, and is neither printed nor
asked. It does not check:

- the Mycelium entries of the MCP clients on this machine;
- whether a session shows on the sessions page;
- hooks, or the switch that turns them off, in another file than that one: a
  project's settings, the ones an organization manages;
- a switch that turns the hooks of another host than Claude Code off.

## Daily flow

```sh
# Browse + capture
mycelium today                              # what waits for you: asks, addressed to you, finished, agenda
mycelium week                               # next 7 days grouped per day
mycelium task list                          # open tasks only, sorted by due/priority
mycelium task list --tag client-acme --all  # include terminal states; filter by tag
mycelium task add "Write release notes" --due tomorrow --tag client-acme
mycelium task add "Tag the release" --parent a1b2 --no-editor   # filed under that task
mycelium task add "Fix the header" --command "1:the suite passes::make test"  # with what done means
mycelium task list --not-takeable contract_missing   # what no agent takes for want of a contract
mycelium note add -m "remember to bump cli version" --task a1b2  # link note → task
mycelium note voice -s 30                   # 30s voice memo (sox/ffmpeg)
mycelium timer start a1b2 --memo "fixing bug"
mycelium timer stop
mycelium timer status                       # running timers + today's billable total

# Edit existing entities
mycelium task edit a1b2 --priority 8 --due tomorrow
mycelium task edit a1b2 --description @     # opens $EDITOR pre-loaded with current body
mycelium task tag add a1b2 urgent
mycelium task comment add a1b2 -m "blocked on staging"
mycelium task remind add a1b2 60            # 60 min before due
mycelium task attach add a1b2 ./scan.pdf ./referto.pdf   # one markdown ref per file
mycelium note edit n9z3 --task -            # '-' clears the link

# Reports + graph
mycelium timer report                       # last 30d by project (hours + billable)
mycelium timer report -g client --since 2026-05-01
mycelium task graph                         # full ASCII dep tree
mycelium task graph a1b2                    # focused: what it waits for, what waits for it
mycelium task wait a1b2 c3d4 --why "reads what it writes"   # a1b2 waits for c3d4 to finish
mycelium task unwait a1b2 c3d4              # says what happens, asks, prints the undo
mycelium task rewait <id>                   # puts that wait back as it was; `task show` lists the ended ones

# Search + advisor
mycelium search "release v1.2"
mycelium what-now --duration 25 --location office
mycelium schedule list                      # AI-computed plan

# Workflows (states + transitions, portable between workspaces)
mycelium workflow list
mycelium workflow export 4a1b | jq .states       # portable doc, no database ids, printed
mycelium workflow export 4a1b -f delivery.json   # written to a file only when you name one

# Browsing
mycelium client list
mycelium project list --client acme
mycelium workspace list
mycelium notif list
mycelium notif send "AC unplugged" -b "battery 40%" -k ac-off-1   # to yourself only, once per key
mycelium open today                         # SPA fallback (browser)
mycelium open a1b2                          # open task detail in the SPA

# Multi-factor (the existing login already prompts for TOTP if 401 mfa_required)
mycelium auth mfa setup                     # prints otpauth URI + ASCII QR + secret
mycelium auth mfa activate 123456           # confirm, then save the backup codes
mycelium auth mfa status
```

Every command supports `--json` for piping into `jq`, scripts, or the
`mycelium-nvim` plugin which shells out to the same binary.

## Your agent sessions

When several Claude Code sessions run at once, `mycelium sessions` says which
one needs you, on every machine, and what each is working on
(docs/adr/0078-a-session-is-what-a-person-steers.md):

```sh
mycelium session install-hooks --apply    # once per machine: the hooks that report
mycelium sessions                         # who needs you first, then who is working
mycelium sessions --pick                  # press a row's key to jump to its tmux pane
mycelium sessions --watch 10              # keep it open in a pane, redrawn every 10 s
```

```
   NEEDS YOU (2)
1  symbolum      waiting for a permission · 4 min   Prove the bound    symbolum:0 symbolum
2  kiwi          finished, your turn · 3 h          -                  kiwi:0 FA
   WORKING (2)
3  humus         working · 12 min                   Fix the sweep      humus:1 dev
4  mycelium      working · 2 min                    -                  on laptop
```

`install-hooks` without `--apply` prints the settings block instead of
merging it; with it, the hooks are added to `~/.claude/settings.json` next to
any you already have, and the previous file is kept beside it. Run again, it
changes only what a new release needs and the hooks whose `mycelium-hook` is
gone, which it makes run this CLI's. A hook that names `mycelium-hook` in a
form of your own is left as it is and nothing is added on its event, since it
may run any of them; the command says so. For a popup
from anywhere in tmux, add to `~/.tmux.conf`:

```
bind-key S display-popup -E -w 90% -h 60% "mycelium sessions --pick"
```

What the hooks send: whether the session is working, blocked on a
permission or a question, or finished and waiting for you, with the
repository's name and the machine's (`MYCELIUM_MACHINE_LABEL` overrides the
hostname). Never a path. The agent inside each session is told a key at its
start, so the worker it opens joins the session's row and the tasks it holds
show there; `mycelium worker open` in the session's shell joins the same way.
A hook that cannot reach Mycelium writes to `~/.local/state/mycelium/hooks.log`
and never slows or breaks the session.

### When to compact or restart: the reset shadow

When you turn it on, in a project you allow, the same hooks also record what a decision rule
recommends at each prompt (continue or compact, on cost, with the quality
terms it could not weigh named beside it) and what the session then did:
compacted manually or automatically, cleared, delegated to a subagent, or
went on (docs/adr/0081-a-reset-is-recommended-in-the-shadow-before-it-is-decided.md).
It acts on nothing and sends nothing. The log in
`~/.local/state/mycelium/reset_shadow/` holds numbers only: no prompt text,
no file content, no path.

```sh
mycelium session reset-shadow allow ~/work/humus   # this root may be recorded
mycelium session reset-shadow on                   # start recording (it starts off)
mycelium session reset-shadow status               # on or off, the roots, the log
mycelium session reset-shadow summary              # recommended against done
mycelium session reset-shadow off                  # stop everywhere; roots and log stay
mycelium session reset-shadow deny ~/work/humus    # stop for this root
MYCELIUM_RESET_SHADOW=off claude                   # one session not recorded
```

The rule behind the recommendations is not yet tested on real sessions, so
nothing is recorded until you run `on`, and each of the three switches
(the session, everywhere, the project) can stop it alone. `on` and `off`
take effect at the next hook event of every session, without restarting it.

A record holds the model, the context size, the call and prompt counts,
whether `HEAD` moved, whether a tool or the API failed, the recommendation
with its cost margin, and the project's name. To erase what was recorded,
delete `log.jsonl` and `log.jsonl.1` in that directory; `status` prints the
exact path.

`summary` counts the prompts you wrote by three columns. A turn the harness
injects (a subagent's hand-back, a task notification) is not a decision: it
is left out and counted, and what follows it belongs to your prompt before
it. Its origin is read from the transcript at the next prompt or at the
session's end; a prompt whose origin was never read is kept and counted as
of unknown origin. `basis` is how the
recommendation was reached: `cost_quality_null` (the model's quality terms
were measured and are not distinguishable from zero, so cost decides) or
`cost_quality_unmeasured` (never measured, so cost decides and the quality
side is unknown). `recommended` is `continue` or `compact`, or `None` for a
model the rule has no price for. `done` is what the session did before its
next prompt: `continue`, `compact_manual`, `compact_auto`, `restart_clean`
(a `/clear`), `delegate` (an Agent or Task call), `reset` (the boundary rule
cleared it), `ended`. A session's last
prompt is counted as waiting, not as continued, and a prompt before the
session's first model call (the first of each session, and the first after a
`/clear`) is counted apart: there was nothing to keep or compact. The quality bounds the rule
used are printed under the table: a cost recommendation is not a quality one.

The table is printed once per arm of the restart experiment
(docs/adr/0119-a-rule-restarts-a-session-at-a-successful-boundary.md): `A`
for sessions left as they are, `B` for sessions cleared at a successful
boundary, `none` for sessions outside it.

### The restart experiment

In a project you add under "Restart experiment" on the sessions page, half
of the sessions you open, drawn at random, are cleared at a successful
boundary: a turn that committed (or delivered its task) with nothing failed
in it. At the end of such a turn the session's own `Stop` hook asks the
server, which first has the session write a handoff to its task's work note;
once the server has it, the hook hands the session's launcher an order to
type `/clear` into it, in the same process and the same terminal, as soon as
the turn has ended. The new
conversation opens as the successor of the old one, and the launcher types
`Continue from the handoff.` into it, so it takes the task back within
seconds and asks you the question the old one was about to ask. The other
half goes on as now, for comparison.

The launcher is `mycelium claude`: Claude Code under a terminal Mycelium
owns, with every argument passed through. Alias it:

```sh
alias claude='mycelium claude'
```

It types `/clear`, and the prompt after it, only when the turn has ended and
your input line is empty; while you type, it waits, and a line you submit
during the turn cancels the order. Before typing `/clear` it checks the
order with the server, which confirms it once, for the reset it decided at
that turn: an order any other process sends to the launcher is never typed.
A clear it could not type within 30 s is recorded as missed, with the reason, in the hooks' log and the reset shadow,
and is not tried again; a prompt it could not type leaves the successor
waiting for you, which the sessions page and `reset-shadow summary` show.
The experiment needs the hooks (`install-hooks --apply`) and a session
started under the launcher; any other session is never cleared, and the
reset shadow keeps recording it.

Run `install-hooks --apply` again after upgrading (`mycelium doctor` says when
it is due): a release can read a new event (2.4.29 added `PreCompact`, the only one that tells a manual compaction
from an automatic one; 2.4.30 added `PostToolUseFailure`, without which a
failed tool call goes unseen; the restart experiment added a second, synchronous
`Stop` hook, `mycelium-hook --boundary`). Claude Code normally picks up the change in
sessions already open; a session that does not list the new hooks in
`/hooks` needs a restart.

## What's left in the browser (deliberately)

- **Invoicing** (issuer profiles, line items, SDI XML/PDF). Visual and
  monthly; the CLI deliberately doesn't replicate it.
- **Writing a workflow**, import included. A workflow says where an agent's
  work needs another worker's check, so a person writes it, and the CLI's
  token is not a person's.
- **MFA QR scan** when an authenticator can't take a paste of the
  otpauth URI. `mycelium auth mfa setup` renders an ASCII QR; fall back to
  the browser SPA if your authenticator is on the same device.

For everything else, run `mycelium open <ref>` to jump to the SPA when you
need a richer view.

## Shell completion

The Homebrew formula installs completion for bash, zsh and fish into
`$(brew --prefix)/share/zsh/site-functions` and its siblings. The system zsh
on macOS does not search that directory: put
`fpath=($(brew --prefix)/share/zsh/site-functions $fpath)` above `compinit`
in `~/.zshrc` if `mycelium <TAB>` offers nothing.

Installed any other way (`uv tool install` on Linux, for example), print the
script with `mycelium completion <shell>` and put it where your shell loads
it from:

```sh
# zsh: a directory in $fpath, added before compinit runs in ~/.zshrc
mkdir -p ~/.zfunc && mycelium completion zsh > ~/.zfunc/_mycelium
#   ~/.zshrc:  fpath=(~/.zfunc $fpath)   # above: autoload -Uz compinit && compinit

# bash (bash-completion)
mycelium completion bash > ~/.local/share/bash-completion/completions/mycelium

# fish
mycelium completion fish > ~/.config/fish/completions/mycelium.fish
```

The script only calls back into `mycelium`, so it does not need regenerating
when the CLI is upgraded. Use it rather than `mycelium --show-completion` or
`--install-completion`: on zsh those write a script that completes nothing on
the first TAB of each shell.

Static completion comes from Typer. **Dynamic** completion on `task_id`
/ `note_id` arguments calls the API at each `<TAB>` and caches the
result for 60 s under `$XDG_CACHE_HOME/mycelium/` so subsequent presses
stay snappy. The cache is per-profile, per-workspace.

Empty/failed lookups (no creds, server down, slow network) silently
return no candidates — completion never blocks or errors.

## Profiles

A profile is a `(base_url, workspace, credential)` triple. The default
profile is `default`; switch with `--profile staging`. Re-running
`mycelium auth login --profile X` re-binds it.

## Configuration

Two files live under `~/.config/mycelium/`:

| File | Purpose | Mode |
| --- | --- | --- |
| `config.toml` | non-secret preferences (base URL, workspace) | 0600 |
| `credentials.toml` | agent token (PAT), token id, identity | 0600 |

Override the config directory with `$MYCELIUM_CONFIG_DIR`.

## License

AGPL-3.0-or-later, same as the rest of the Mycelium monorepo.
