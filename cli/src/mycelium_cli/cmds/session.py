"""``mycelium sessions`` and ``mycelium session ...``: which of your agent
sessions needs you, and the hooks that tell Mycelium (docs/adr/0078).

``mycelium sessions`` answers "which one needs me" for every session of the
workspace, on every machine, and takes you to the tmux pane of the one you
pick on this machine. It reads three sources, in this order of authority:

1. Claude Code's registry of the sessions alive here, the only source that
   knows a session is at a prompt right now;
2. the state files the hooks wrote, which say which Mycelium session each
   local session opened;
3. the server, which knows the tasks each session's agent holds and the
   sessions on other machines.

Where the registry and the server disagree about a session on this machine,
the registry is the fresher of the two (``Stop`` does not fire on an
interrupt, so the server can be left at "working"), and the view sends the
correction before it reads the page. The page is then drawn in the server's
order, so the CLI and the web never disagree about who comes first.

``mycelium session install-hooks`` prints the Claude Code settings that run
``mycelium-hook`` on the session's events, and with ``--apply`` merges them
into the settings file, keeping a copy of the previous one.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shlex
import shutil
import sys
import time
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Group as RichGroup
from rich.live import Live
from rich.table import Table
from rich.text import Text

from agent_harness_adapters import discovery
from agent_harness_adapters.adapter import AgentHostAdapter, DeliveringHost
from agent_harness_adapters.delivery import ToolKind
from agent_harness_adapters.registration import Delivering
from agent_harness_adapters.vocabulary import HostCapability, HostId, LiveSession
from mycelium_cli import agent_host, delivering, hook_entry
from mycelium_cli import session_sync as sync
from mycelium_cli.cmds._common import client, get_json
from mycelium_cli.http import CLIError
from mycelium_cli.ui import emit_json, err, json_mode, out, plain

app = typer.Typer(
    no_args_is_help=True,
    help="The hooks that tell Mycelium whether an agent session needs you.",
)

#: The keys a row can be picked with, in order: digits first, the hand is
#: already there.
_KEYS = "123456789abcdefghijklmnopqrstuvwxyz"

_GROUP_TITLES = {
    "asks_you": "ASKS YOU",
    "finished_unseen": "FINISHED, NOT SEEN",
    "working": "WORKING",
    "seen": "SEEN",
    "quiet": "GONE QUIET",
}

#: The server's groups, in its order (``services/agent_sessions.GROUPS`` in
#: the core); a test holds the two together, so a group the server adds is
#: not dropped from this view without a failure.
GROUPS = tuple(_GROUP_TITLES)


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------


def tasks_words(row: dict[str, Any], now: dt.datetime) -> str:
    """The tasks of a row: what it touched in its last turn, with the state
    each is in now (a task it delivered to verify is no longer held), then
    what it holds and did not touch. A hold the server reads as stale (no
    write of its holder on the task past the limit, docs/adr/0078,
    amendment of 2026-12-13) says for how long, wherever the task is."""
    held = row.get("held") or []
    stale = {h["task_id"]: h["idle_since"] for h in held if h.get("stale")}

    def mark(task_id: str) -> str:
        since = stale.get(task_id)
        if since is None:
            return ""
        return f", nothing written {duration((now - _ts(since)).total_seconds())}"

    touched = row.get("touched") or []
    seen = {t["task_id"] for t in touched}
    parts = [f"{t['title']} ({t['state']}{mark(t['task_id'])})" for t in touched]
    parts += [
        f"{h['title']} (held{mark(h['task_id'])})" if h["task_id"] in stale else h["title"]
        for h in held
        if h["task_id"] not in seen
    ]
    more = int(row.get("touched_more") or 0)
    if more:
        parts.append(f"+{more}")
    return ", ".join(parts)


def duration(seconds: float) -> str:
    """How long, the way a person says it at a glance: 40 s, 12 min, 3 h,
    2 d. Coarser as it grows, because "3 h 12 min" is a number nobody acts
    on differently from "3 h"."""
    s = max(0, int(seconds))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    if s < 86400:
        return f"{s // 3600} h"
    return f"{s // 86400} d"


def state_words(row: dict[str, Any], now: dt.datetime) -> str:
    """The state of a row in words, with how long it has been so."""
    since = row.get("attention_since")
    for_ = f" · {duration((now - _ts(since)).total_seconds())}" if since else ""
    attention = row.get("attention")
    if attention == "blocked":
        what = (
            "waiting for a permission"
            if row.get("blocked_on") == "permission"
            else "waiting for an answer"
        )
        return what + for_
    if row.get("successor_waiting"):
        # A reset's successor no prompt has reached (docs/adr/0119 section 6):
        # it finished nothing, and waits for the person to start it.
        return "successor waiting for a prompt" + for_
    if attention == "your_turn":
        return "finished, your turn" + for_
    heard = f"{duration((now - _ts(row['heard_at'])).total_seconds())}"
    if row.get("group") == "quiet":
        return f"no news for {heard}"
    if attention == "working":
        return "working" + for_
    return f"not reporting · seen {heard} ago"


def _ts(raw: str) -> dt.datetime:
    return dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))


def _name(row: dict[str, Any]) -> str:
    return row.get("project") or row.get("title") or row.get("label") or row.get("machine") or "?"


# ---------------------------------------------------------------------------
# Gathering
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class View:
    """What is drawn: the server's rows in its order, each with the pane it
    is in when it runs on this machine, and what could not be read."""

    rows: list[dict[str, Any]]
    now: dt.datetime
    panes: dict[str, agent_host.Pane] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    local_only: bool = False


def _correct(
    live: list[LiveSession], states: dict[str, agent_host.HookState], notes: list[str]
) -> None:
    """Bring the server in line with the live registries for this machine: open
    the live sessions the hooks never opened (hooks installed after they
    started), send the state the registry sees where it differs from what
    was last sent, and close what is no longer alive, per host."""
    by_host: dict[str, list[LiveSession]] = {}
    for s in live:
        by_host.setdefault(s.agent, []).append(s)
        want = discovery.attention_of(s)
        st = states.get(s.host_ref)
        if st is not None and st.sent == f"{want[0]}:{want[1] or ''}":
            continue
        try:
            sync.report(s.host_ref, s.cwd, want[0], want[1], agent=s.agent, title=s.name)
        except (CLIError, agent_host.HookStateError) as exc:
            notes.append(f"could not update {agent_host.project_name(s.cwd)}: {exc}")
    for host_id, host_live in by_host.items():
        try:
            sync.reconcile(force=True, live=host_live, host=host_id)
        except CLIError as exc:
            notes.append(f"could not tell the server which {host_id} sessions are alive: {exc}")


def gather(*, correct: bool = True) -> View:
    live, notes = discovery.collect_live_sessions()
    panes_by_ref = agent_host.panes_of(live)
    logged_in = sync.logged_in()
    states: dict[str, agent_host.HookState] = {}
    try:
        if correct and logged_in and live:
            _correct(live, agent_host.all_states(), notes)
        states = agent_host.all_states()
    except agent_host.HookStateError as exc:
        notes.append(f"{exc}: which pane holds which session is not known")
    by_session = {st.session_id: st.host_ref for st in states.values()}
    if logged_in:
        try:
            with client(timeout=10.0) as c:
                page = get_json(c.get("/sessions"))
            panes = {
                str(r["session_id"]): panes_by_ref[by_session[str(r["session_id"])]]
                for r in page["sessions"]
                if r.get("session_id")
                and str(r["session_id"]) in by_session
                and by_session[str(r["session_id"])] in panes_by_ref
            }
            return View(rows=page["sessions"], now=_ts(page["now"]), panes=panes, notes=notes)
        except CLIError as exc:
            notes.append(f"Mycelium could not be reached ({exc}); showing this machine only")
    else:
        notes.append("not logged in to Mycelium (mycelium auth login); showing this machine only")
    return _local_view(live, panes_by_ref, notes)


def _local_view(
    live: list[LiveSession],
    panes_by_ref: dict[str, agent_host.Pane],
    notes: list[str],
) -> View:
    """This machine's sessions from the registry alone, when the server
    cannot be asked. Ordered blocked, your turn, working: the server's order
    without the durations it measures, which nothing here can."""
    rank = {"blocked": 0, "your_turn": 1, "working": 2}
    rows: list[dict[str, Any]] = []
    panes: dict[str, agent_host.Pane] = {}
    for s in live:
        attention, blocked_on = discovery.attention_of(s)
        key = f"local:{s.host_ref}"
        rows.append(
            {
                "session_id": key,
                "agent": s.agent,
                "project": agent_host.project_name(s.cwd),
                "title": s.name,
                "machine": agent_host.machine_label(),
                "attention": attention,
                "blocked_on": blocked_on,
                "attention_since": None,
                "heard_at": dt.datetime.now(dt.UTC).isoformat(),
                # Without the server there is no last answer to read a
                # question from: a blocked session asks, a finished one is
                # only finished.
                "group": {
                    "blocked": "asks_you",
                    "your_turn": "finished_unseen",
                }.get(attention, "working"),
                "held": [],
            }
        )
        if s.host_ref in panes_by_ref:
            panes[key] = panes_by_ref[s.host_ref]
    rows.sort(key=lambda r: rank[r["attention"]])
    return View(rows=rows, now=dt.datetime.now(dt.UTC), panes=panes, notes=notes, local_only=True)


# ---------------------------------------------------------------------------
# Drawing
# ---------------------------------------------------------------------------


def _where(row: dict[str, Any], view: View, *, wide: bool = True) -> str:
    bits: list[str] = []
    pane = view.panes.get(str(row.get("session_id")))
    if pane is not None:
        bits.append(f"{pane.target} {pane.window_name}".strip() if wide else pane.target)
    else:
        machine = row.get("machine")
        here = agent_host.machine_label()
        if machine and machine != here:
            bits.append(f"on {machine}")
    agent = row.get("agent")
    if agent and agent != "unknown":
        model = row.get("model")
        name = str(row.get("agent_name") or agent)
        bits.append(f"{name} ({model})" if model else name)
    return " · ".join(bits)


#: What the person cannot do in a session, or not see of it, in words.
_MISSING_WORDS: dict[str, str] = {
    HostCapability.LIVE_REGISTRY: "no live registry",
    HostCapability.LIFECYCLE_EVENTS: "no lifecycle hooks",
    HostCapability.CONTEXT_INJECTION: "no context injection",
    HostCapability.WAKE: "wake unavailable",
    HostCapability.USAGE_EXPORT: "no usage export",
    HostCapability.HUB_SESSION_ID: "no hub session id",
    HostCapability.RESUME: "cannot be resumed",
    HostCapability.PERMISSION_PROMPTS: "cannot ask for a permission",
    HostCapability.MESSAGES_IN_TURN: "takes messages only between turns",
}


def _gaps(rows: list[dict[str, Any]]) -> list[str]:
    """What the sessions lack, a line for each service and set of gaps, with
    the sessions it is about: two of one service differ when a relay serves
    only one. Under the table and not in it, where the last column is cut at
    28 characters and the words would not be read.

    Nothing for a row the server did not send (no such field) and for a
    worker outside any session, which has no service to say it of. A
    capability a newer server names is shown by its key."""
    found: dict[tuple[str, str], list[str]] = {}
    for r in rows:
        if not r.get("session_id") or "missing_capabilities" not in r:
            continue
        missing = r["missing_capabilities"]
        if missing is None:
            words = "capabilities not declared"
        elif missing:
            words = ", ".join(_MISSING_WORDS.get(c, c) for c in missing)
        else:
            continue
        service = str(r.get("agent_name") or r.get("agent"))
        found.setdefault((service, words), []).append(_name(r))
    return [
        f"{service} ({', '.join(dict.fromkeys(names))}): {words}"
        for (service, words), names in found.items()
    ]


def render(view: View, *, keys: bool) -> RichGroup:
    """One table for every group, so the columns line up down the screen,
    with each group's title as a section row. Widths in the order a person
    reads: who, then whether it needs them, then on what, then where; the
    key column never shrinks, because a row without its key cannot be
    picked."""
    parts: list[Any] = []
    if not view.rows:
        parts.append(
            Text(
                "No agent sessions are open. Run `mycelium session install-hooks` to have "
                "your agent sessions show here.",
                style="dim",
            )
        )
    # Below 100 columns the window name goes and the name narrows: the
    # widths then fit 80 columns, so the key column is never the one
    # squeezed out (measured at 80 columns, where it was).
    wide = out().width >= 100
    t = Table(box=None, show_header=False, pad_edge=False, expand=False, padding=(0, 2, 0, 0))
    if keys:
        t.add_column(min_width=1, max_width=1, no_wrap=True, style="bold cyan")
    t.add_column(
        min_width=12, max_width=24 if wide else 16, no_wrap=True, overflow="ellipsis", style="bold"
    )
    t.add_column(min_width=26, no_wrap=True, overflow="ellipsis")
    t.add_column(min_width=10, max_width=48, no_wrap=True, overflow="ellipsis")
    t.add_column(
        min_width=8, max_width=28 if wide else 16, no_wrap=True, overflow="ellipsis", style="dim"
    )
    index = 0
    width = 5 if keys else 4
    for group in GROUPS:
        rows = [r for r in view.rows if r.get("group") == group]
        if not rows:
            continue
        style = {
            "asks_you": "bold yellow",
            "finished_unseen": "bold green",
            "working": "bold",
            "seen": "bold dim",
            "quiet": "bold dim",
        }[group]
        title = Text(f"{_GROUP_TITLES[group]} ({len(rows)})", style=style)
        if index:
            t.add_row(*([""] * width))
        t.add_row(*([""] if keys else []), title, *([""] * (width - (2 if keys else 1))))
        for r in rows:
            attention = r.get("attention")
            word_style = {"blocked": "yellow", "your_turn": "green"}.get(attention or "", "")
            if r.get("group") == "quiet":
                word_style = "dim"
            held = tasks_words(r, view.now)
            cells: list[Any] = []
            if keys:
                cells.append(_KEYS[index] if index < len(_KEYS) else "")
            cells += [
                Text(_name(r)),
                Text(state_words(r, view.now), style=word_style),
                Text(held or "-", style="" if held else "dim"),
                # Text, not a string: both carry words a host or a person
                # wrote, which the table would read as markup.
                Text(_where(r, view, wide=wide)),
            ]
            t.add_row(*cells)
            index += 1
    if view.rows:
        parts.append(t)
    for line in _gaps(view.rows):
        parts.append(Text(line, style="dim"))
    for n in view.notes:
        parts.append(Text(n, style="dim italic"))
    return RichGroup(*parts)


def _pickable(view: View) -> list[dict[str, Any]]:
    return [r for g in GROUPS for r in view.rows if r.get("group") == g]


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def sessions(
    pick: Annotated[
        bool,
        typer.Option(
            "--pick",
            "-p",
            help="Press a session's key to switch tmux to it. Made for a popup: "
            'bind S display-popup -E "mycelium sessions --pick"',
        ),
    ] = False,
    watch: Annotated[
        float | None,
        typer.Option(
            "--watch", "-w", help="Redraw every N seconds, for a pane kept open beside the work."
        ),
    ] = None,
) -> None:
    """Which of your agent sessions needs you, on every machine, and what
    each is working on."""
    if json_mode():
        view = gather()
        emit_json(
            [
                {
                    **r,
                    "tmux": (
                        view.panes[str(r["session_id"])].target
                        if str(r.get("session_id")) in view.panes
                        else None
                    ),
                }
                for r in view.rows
            ]
        )
        return
    if watch is not None:
        interval = max(2.0, watch)
        with Live(render(gather(), keys=False), console=out(), auto_refresh=False) as live:
            try:
                while True:
                    time.sleep(interval)
                    live.update(render(gather(), keys=False), refresh=True)
            except KeyboardInterrupt:
                return
    view = gather()
    out().print(render(view, keys=pick))
    if not pick:
        return
    rows = _pickable(view)
    if not rows:
        typer.getchar()
        return
    err().print("[dim]press a key to go to that session, any other key to close[/dim]")
    ch = typer.getchar()
    if ch not in _KEYS[: len(rows)]:
        return
    row = rows[_KEYS.index(ch)]
    pane = view.panes.get(str(row.get("session_id")))
    if pane is None:
        where = row.get("machine") or "another machine"
        err().print(plain(f"{_name(row)} is not in a tmux pane here ({where})", "yellow"))
        typer.getchar()
        return
    agent_host.switch_to(pane)


@app.command("hook", hidden=True)
def hook(
    host: Annotated[
        str,
        typer.Option("--host", help="Agent host identifier (claude_code, codex, gemini_cli, agy)."),
    ] = HostId.CLAUDE_CODE.value,
) -> None:
    """What every agent host's hook runs (installed as ``mycelium-hook``,
    which starts faster). Reads the hook's payload on stdin."""
    from mycelium_cli.session_hook import main

    raise typer.Exit(main(["--host", host]))


# ---------------------------------------------------------------------------
# install-hooks
# ---------------------------------------------------------------------------


#: On ``SessionStart`` only: start the relay that writes messages from the
#: sessions page into the session (docs/adr/0079).
def hook_command() -> str:
    """This CLI's own ``mycelium-hook``: a path, not yet quoted for a shell."""
    found = shutil.which(hook_entry.MARK)
    if found:
        return os.path.abspath(found)  # PATH may name a directory relative to this one
    beside = Path(sys.argv[0]).resolve().parent / hook_entry.MARK
    return str(beside) if beside.exists() else hook_entry.MARK


def refusable() -> Collection[ToolKind] | None:
    """The kinds of tool a call may be refused for on this machine, None when
    its hooks only observe (docs/adr/0134): it has no deliverer, or that has
    nothing to do with this machine."""
    try:
        deliverer = delivering.find()
        delivers = deliverer is not None and deliverer.delivers()
        return deliverer.refusable if deliverer is not None and delivers else None
    except discovery.ADAPTER_FAULTS as exc:
        said = f"{type(exc).__name__}: {exc}"
        raise CLIError(f"this machine's deliverer ({delivering.MODULE}) fails: {said}") from exc


def wanted_hooks(
    adapter: AgentHostAdapter, executable: str, *, relay: bool = False
) -> dict[str, Any]:
    """The hooks a host is to have, by event, from the one table its adapter
    holds. An adapter puts options after what it is given, so it is given the
    executable quoted, and each option in the one spelling
    :mod:`~mycelium_cli.hook_entry` reads back."""
    return _hooks(adapter, executable, relay=relay, kinds=refusable())


def _hooks(
    adapter: AgentHostAdapter,
    executable: str,
    *,
    relay: bool,
    kinds: Collection[ToolKind] | None,
) -> dict[str, Any]:
    """Those of a machine that delivers, or with ``kinds`` None of one that
    observes. A host that can be handed nothing is observed on either."""
    command = shlex.quote(executable)
    flag = hook_entry.RELAY_FLAG if relay else None
    if kinds is None or not isinstance(adapter, DeliveringHost):
        return adapter.hooks_config(command, relay=flag, boundary=hook_entry.Mode.BOUNDARY)
    asked = Delivering(hook_entry.Mode.DELIVER, hook_entry.EVENT_OPTION, kinds)
    return adapter.delivering_hooks(command, asked, relay=flag, boundary=hook_entry.Mode.BOUNDARY)


def hooks_block(executable: str, *, relay: bool = False) -> dict[str, list[dict[str, Any]]]:
    """:func:`wanted_hooks` for Claude Code."""
    claude = discovery.get_host(HostId.CLAUDE_CODE.value)
    return wanted_hooks(claude, executable, relay=relay)


def our_hooks(entries: Any) -> Iterator[dict[str, Any]]:
    """The hook entries under one event that name ``mycelium-hook``, whatever
    the host nests them in: Claude Code, Codex and Gemini CLI group them
    under ``hooks``, ``agy`` lists some of them bare. What one of them runs is
    for :func:`_read` to say, and it may not be able to."""
    if isinstance(entries, list):
        for e in entries:
            yield from our_hooks(e)
    elif isinstance(entries, dict):
        if hook_entry.names(entries):
            yield entries
        yield from our_hooks(entries.get("hooks"))


def _read(entries: Any, executable: str) -> list[hook_entry.HookCommand | None]:
    """What each of :func:`our_hooks` runs, None for one that does not say."""
    return [hook_entry.read(h, executable) for h in our_hooks(entries)]


def read_hooks(
    document: dict[str, Any], adapter: AgentHostAdapter, executable: str
) -> dict[str, list[hook_entry.HookCommand | None]]:
    """What the entries of a host's settings that name ``mycelium-hook`` run,
    by event; None for one whose form this CLI does not write, which does
    not say what it runs."""
    events = document.get(adapter.hooks_key)
    found = {
        event: _read(entries, executable)
        for event, entries in (events.items() if isinstance(events, dict) else ())
    }
    return {event: hooks for event, hooks in found.items() if hooks}


def _repoint(entries: Any, executable: str) -> bool:
    """Make the entries of ours that run a deleted executable run this one.
    An upgrade that moves the CLI (another installer, a removed virtualenv)
    leaves them so, and every event of every session then fails without a
    line in the log, which only a hook that starts can write. An entry that
    runs an executable that exists is left as it is, another installation
    included: which one to use is the person's choice."""
    if shutil.which(executable) is None:
        return False
    changed = False
    for h in our_hooks(entries):
        ours = hook_entry.read(h, executable)
        if ours is not None and ours.found is None:
            h["command"] = hook_entry.HookCommand(executable, ours.options).spelled()
            changed = True
    return changed


def _switch_relay(entries: Any, executable: str, *, on: bool) -> bool:
    changed = False
    for h in our_hooks(entries):
        ours = hook_entry.read(h, executable)
        if ours is None or not ours.opens or ours.relay == on:
            continue
        others = tuple(o for o in ours.options if o != hook_entry.RELAY_FLAG)
        options = (*others, hook_entry.RELAY_FLAG) if on else others
        h["command"] = hook_entry.HookCommand(ours.executable, options).spelled()
        changed = True
    return changed


#: What tells one entry of ours from another on one event: what it does, which
#: of the processes of a start it is, and for which tools it runs.
_Job = tuple[hook_entry.Mode, int | None, str | None]


def _jobs(
    entries: Any, executable: str, matcher: str | None = None
) -> Iterator[tuple[_Job, dict[str, Any]]]:
    """Our entries under one event that say what they run, each with its job.
    Which tools an entry that delivers runs for is ours to say; one that
    observes may have been given a matcher by the person, and keeps it."""
    if isinstance(entries, list):
        for e in entries:
            yield from _jobs(e, executable, matcher)
    elif isinstance(entries, dict):
        if hook_entry.names(entries) and (ours := hook_entry.read(entries, executable)):
            delivers = ours.mode is hook_entry.Mode.DELIVER
            yield (ours.mode, ours.asked.copy, matcher if delivers else None), entries
        yield from _jobs(entries.get("hooks"), executable, entries.get("matcher"))


def _without(entries: list[Any], gone: list[dict[str, Any]]) -> list[Any]:
    """The entries under one event but for those in ``gone``, and for a group
    that held nothing else."""
    out: list[Any] = []
    for e in entries:
        if any(e is g for g in gone):
            continue
        inner = e.get("hooks") if isinstance(e, dict) else None
        if isinstance(inner, list) and inner != (left := _without(inner, gone)):
            if not left:
                continue
            e = {**e, "hooks": left}
        out.append(e)
    return out


def _reform(
    current: list[Any], wanted: list[Any], executable: str, *, delivers: bool
) -> list[Any] | None:
    """The entries of one event once ours do what is ``wanted`` there; None
    when they do, or when one does not say what it runs.

    An entry that delivers reports its event too, so where one is wanted the
    entry that only observes goes, or every event would be reported twice; and
    a delivering one goes where none is wanted, or the session would wait for
    a process with nothing to hand over."""
    if None in _read(current, executable):
        return None
    here = list(_jobs(current, executable))
    does, want = {job for job, _ in here}, {job for job, _ in _jobs(wanted, executable)}
    replaced = {hook_entry.Mode.DELIVER, *([hook_entry.Mode.ATTENTION] if delivers else [])}
    gone = [entry for job, entry in here if job not in want and job[0] in replaced]
    added = [w for w in wanted if not does & {job for job, _ in _jobs(w, executable)}]
    if not gone and not added:
        return None
    was = [ours for g in gone if (ours := hook_entry.read(g, executable)) is not None]
    for entry in our_hooks(added) if was else ():
        ours = hook_entry.read(entry, executable)
        if ours is None:
            continue
        # The person's two choices: which installation runs, and the relay.
        options = ours.options
        if ours.opens and not ours.relay and any(w.relay for w in was):
            options = (*options, hook_entry.RELAY_FLAG)
        entry["command"] = hook_entry.HookCommand(was[0].executable, options).spelled()
    return [*_without(current, gone), *added]


def merge_host_hooks(
    document: dict[str, Any],
    adapter: AgentHostAdapter,
    executable: str,
    *,
    relay: bool | None = None,
) -> list[str]:
    """What ``install-hooks --apply`` does to a host's settings, in memory:
    add to every event the hooks it does not run yet, make the ones
    whose executable is gone run ``executable``, put hooks that deliver in the
    place of those that observe or the reverse, as this machine is to have
    them, and with ``relay`` True or False turn the relay on or off where it
    runs already; return the events changed. None leaves the relay as it is, so
    running the command again never turns it off unasked. Every other entry is
    left exactly as it is:
    another tool's, and one that names our executable in a form this CLI does
    not write, which :func:`read_hooks` tells. Such a one may run any of
    ours, so none is added on its event: two would open every session twice.

    The one rule for whether a host's hooks are current: ``mycelium doctor``
    runs it on a copy."""
    hooks = document.setdefault(adapter.hooks_key, {})
    if not isinstance(hooks, dict):
        raise CLIError(f"{adapter.hooks_key!r} is not a JSON object")
    changed = [event for event, entries in hooks.items() if _repoint(entries, executable)]
    kinds = refusable()
    wanted = _hooks(adapter, executable, relay=bool(relay), kinds=kinds)
    # Those of a machine of the other kind, which may have been this one.
    other = _hooks(adapter, executable, relay=False, kinds=() if kinds is None else None)
    for event in dict.fromkeys((*wanted, *other)):
        current = hooks.get(event, [])
        if not isinstance(current, list):
            raise CLIError(f"{event!r} under {adapter.hooks_key!r} is not a JSON array")
        formed = _reform(current, wanted.get(event, []), executable, delivers=kinds is not None)
        if formed is not None:
            current = formed
            if formed:
                hooks[event] = formed
            else:
                del hooks[event]
        switched = (
            relay is not None
            and event == "SessionStart"
            and adapter.capabilities.wake
            and _switch_relay(current, executable, on=relay)
        )
        if (formed is not None or switched) and event not in changed:
            changed.append(event)
    return changed


def merge_hooks(
    settings: dict[str, Any], executable: str, *, relay: bool | None = None
) -> list[str]:
    """:func:`merge_host_hooks` for Claude Code."""
    claude = discovery.get_host(HostId.CLAUDE_CODE.value)
    return merge_host_hooks(settings, claude, executable, relay=relay)


def host_settings_path(adapter: AgentHostAdapter) -> Path:
    """The file the host reads its hooks from."""
    paths = {
        HostId.CLAUDE_CODE.value: "~/.claude/settings.json",
        HostId.CODEX.value: "~/.codex/hooks.json",
        HostId.GEMINI_CLI.value: "~/.gemini/settings.json",
        HostId.AGY.value: "~/.gemini/config/hooks.json",
    }
    return Path(paths.get(adapter.host_id, "~/.claude/settings.json")).expanduser()


def read_settings(path: Path) -> dict[str, Any]:
    """A host's settings file, empty when there is none."""
    try:
        document = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except OSError as exc:
        raise CLIError(f"{path} could not be read ({exc.strerror})") from exc
    except json.JSONDecodeError as exc:
        raise CLIError(f"{path} is not JSON from line {exc.lineno}, column {exc.colno}") from exc
    except ValueError as exc:
        raise CLIError(f"{path} is not UTF-8 text") from exc
    if not isinstance(document, dict):
        raise CLIError(f"{path} does not hold a JSON object")
    return document


def _settings_bytes(document: dict[str, Any]) -> bytes:
    """A settings file as the hosts write it, two spaces and characters as
    themselves, so that what is not ours comes out as it went in. Encoded
    whole before the file is opened: a failure then leaves the file alone."""
    try:
        return (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode()
    except UnicodeEncodeError:  # half of a surrogate pair, which only an escape can carry
        return (json.dumps(document, indent=2) + "\n").encode()


_TMUX_BINDING = 'bind-key S display-popup -E -w 90% -h 60% "mycelium sessions --pick"'


@app.command("install-hooks")
def install_hooks(
    apply: Annotated[
        bool,
        typer.Option(
            "--apply",
            help="Merge the hooks into the settings file, keeping a copy of the previous one.",
        ),
    ] = False,
    host: Annotated[
        str,
        typer.Option(
            "--host",
            help="Agent host to configure (claude_code, codex, gemini_cli, agy).",
        ),
    ] = HostId.CLAUDE_CODE.value,
    settings_path: Annotated[
        Path | None,
        typer.Option(
            "--settings",
            help="Settings file to merge into (default: ~/.claude/settings.json for claude_code).",
        ),
    ] = None,
    relay: Annotated[
        bool | None,
        typer.Option(
            "--relay/--no-relay",
            help=(
                "Let the sessions on this machine receive messages written on the Mycelium "
                "sessions page. Left as it is when neither is given."
            ),
        ),
    ] = None,
) -> None:
    """Make your agent sessions show in Mycelium: the hooks that report
    whether a session needs you, and a tmux key to jump to the one that does.

    Without --apply it prints what to add and changes nothing. With it, the
    hook is added to each event that does not run it yet, one that runs a
    deleted executable is pointed at this CLI's, and every other hook in the
    file is left as it is, so running it again is safe. A hook that names
    mycelium-hook in a form of your own (a wrapper, a pipe) is left as it is
    too, and said.

    Run it again after upgrading the CLI: a new release can read a new event.
    `mycelium doctor` says when it is due."""
    try:
        adapter = discovery.get_host(host)
    except discovery.UnknownHostError as exc:
        raise CLIError(str(exc)) from exc
    command = hook_command()
    path = settings_path.expanduser() if settings_path else host_settings_path(adapter)
    if not apply:
        block = wanted_hooks(adapter, command, relay=bool(relay))
        out().print(
            plain(f"Add to {path} for {adapter.display_name} (or run again with --apply):\n")
        )
        out().print_json(json.dumps({adapter.hooks_key: block}))
        out().print(
            f"\nAnd to ~/.tmux.conf, for a popup with every session:\n\n  {_TMUX_BINDING}\n"
        )
        return
    try:
        document = read_settings(path)
        changed = merge_host_hooks(document, adapter, command, relay=relay)
    except CLIError as exc:
        raise CLIError(f"{exc}; nothing was changed in {path}.") from exc
    if not changed:
        out().print(plain(f"The hooks are already in {path}; nothing changed."))
    else:
        if path.exists():
            stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = path.with_name(f"{path.name}.bak-{stamp}")
            shutil.copy2(path, backup)
            out().print(plain(f"Previous settings kept in {backup}"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_settings_bytes(document))
        out().print(
            plain(
                f"Wrote the Mycelium hook for {adapter.display_name} on {', '.join(changed)} "
                f"in {path}."
            )
        )
        if adapter.capabilities.live_registry:
            out().print(
                "Sessions started from now on report themselves; running ones show up the first "
                "time you run `mycelium sessions`."
            )
    if unread := [e for e, h in read_hooks(document, adapter, command).items() if None in h]:
        out().print(
            plain(
                f"Left as they are: hooks on {', '.join(unread)} that name mycelium-hook in a form "
                "this command does not write. One of them may run it, so it is not added a second "
                "time there: add by hand what they do not run, of what this command prints for the "
                "event without --apply."
            )
        )
    out().print(f"\nFor a popup with every session, add to ~/.tmux.conf:\n\n  {_TMUX_BINDING}\n")


# ---------------------------------------------------------------------------
# reset-shadow
# ---------------------------------------------------------------------------

shadow_app = typer.Typer(
    no_args_is_help=True,
    help=(
        "Record, without acting, what a decision rule would recommend at each prompt "
        "(continue or compact) beside what the session did. Local only, per project."
        "\n\n"
        "It starts off. Recording needs all three switches: the project is under a "
        "root added with `allow`, `on` has been run, and the session was not started "
        "with MYCELIUM_RESET_SHADOW=off. Each one alone stops it."
        "\n\n"
        "Each record holds numbers and labels only: the model, the context size, "
        "the call and prompt counts, whether HEAD moved, whether a tool or the API "
        "failed, the recommendation with its cost margin, and what the session did "
        "next (compaction and its trigger, clear, delegation to a subagent, end). "
        "Never prompt text, file content or a path; the project appears by name. "
        "Nothing is sent anywhere."
        "\n\n"
        "The log is ~/.local/state/mycelium/reset_shadow/log.jsonl, rotated past 40 MB "
        "with one previous file kept; `status` prints its real path. To erase what was "
        "recorded, delete that directory's log.jsonl and log.jsonl.1."
        "\n\n"
        "It needs the hooks (`mycelium session install-hooks --apply`): Claude Code "
        "normally picks them up in open sessions too, and a session that does not "
        "list them in /hooks needs a restart. The rule and its parameters are in "
        "docs/adr/0081."
    ),
)
app.add_typer(shadow_app, name="reset-shadow")


@shadow_app.command("allow")
def shadow_allow(
    path: Annotated[Path, typer.Argument(help="A project root; its subdirectories are included.")],
) -> None:
    """Allow recording for sessions under PATH. Nothing leaves this machine,
    and nothing is recorded until `on`."""
    from mycelium_cli import reset_shadow

    root = reset_shadow.allow(str(path))
    state = (
        "on" if reset_shadow.settings().enabled else "off: run `mycelium session reset-shadow on`"
    )
    out().print(plain(f"Allowed {root}. Recording is {state}."))
    out().print("It takes effect with the hooks installed (`mycelium session install-hooks`).")


@shadow_app.command("deny")
def shadow_deny(path: Annotated[Path, typer.Argument(help="A root added with allow.")]) -> None:
    """Stop recording for sessions under PATH. What was recorded stays in the log.

    PATH must be a root added with `allow`, not a directory inside one; `status`
    lists them."""
    from mycelium_cli import reset_shadow

    if not reset_shadow.deny(str(path)):
        raise CLIError(f"{path} is not an allowed root; `mycelium session reset-shadow status`.")
    out().print(plain(f"No longer recording under {path}."))


@shadow_app.command("on")
def shadow_on() -> None:
    """Start recording, in the allowed projects only.

    It takes effect at the next hook event of every session that runs the
    hooks, without restarting it. A session started with
    MYCELIUM_RESET_SHADOW=off stays unrecorded."""
    from mycelium_cli import reset_shadow

    s = reset_shadow.set_enabled(True)
    if not s.roots:
        out().print("Recording is on, but no project is allowed yet: nothing will be recorded.")
        return
    out().print(f"Recording is on for {len(s.roots)} allowed root(s).")


@shadow_app.command("off")
def shadow_off() -> None:
    """Stop recording everywhere. The allowed projects and the log are kept.

    It takes effect at the next hook event of every session. To leave out a
    single session instead, start it with MYCELIUM_RESET_SHADOW=off; to leave
    out a project, `deny` it."""
    from mycelium_cli import reset_shadow

    reset_shadow.set_enabled(False)
    out().print("Recording is off. `on` resumes it with the same projects.")


@shadow_app.command("status")
def shadow_status() -> None:
    """Whether recording is on, the allowed roots, and this shell's switch.

    The shell's switch is MYCELIUM_RESET_SHADOW as this shell has it, which is
    what a session started from here would inherit; a value other than on or
    off counts as off. Also the log's path and size. With --json, the same
    fields as an object."""
    from mycelium_cli import reset_shadow

    s = reset_shadow.settings()
    try:
        session = reset_shadow.session_switch()
        session_text = "off" if session is False else "not set"
    except ValueError as exc:
        session_text = f"off ({exc})"
    log = reset_shadow.log_path()
    if json_mode():
        emit_json(
            {
                "enabled": s.enabled,
                "roots": list(s.roots),
                "session_switch": session_text,
                "log": str(log),
                "log_bytes": log.stat().st_size if log.exists() else 0,
            }
        )
        return
    out().print(f"recording: {'on' if s.enabled else 'off'}")
    out().print(plain(f"{reset_shadow.ENV_SWITCH} in this shell: {session_text}"))
    out().print(plain(f"log: {log} ({log.stat().st_size if log.exists() else 0} bytes)"))
    if not s.roots:
        out().print("allowed roots: none")
    for r in s.roots:
        out().print(plain(f"allowed: {r}"))


@shadow_app.command("summary")
def shadow_summary() -> None:
    """What the rule recommended against what each session then did.

    One row per combination, counting the prompts you wrote. A turn the
    harness injects (a subagent's hand-back, a task notification) is not a
    decision: it is left out and counted, and what follows it belongs to your
    prompt before it. Its origin is read from the transcript at the next
    prompt or at the session's end, so a prompt whose origin was never read
    (an older record, a session killed before its end) is kept and counted
    as of unknown origin.

    basis says how the
    recommendation was reached: cost_quality_null (the model's quality terms
    were measured and are not distinguishable from zero, so cost decides),
    cost_quality_unmeasured (they were never measured for it, so cost decides
    and the quality side is unknown). quality_and_cost is reserved for a rule
    that weighs measured quality terms, and none does yet. recommended is
    continue or compact, or None for a model the rule has no price for. done is
    what the session did before its next prompt: continue, compact_manual,
    compact_auto, restart_clean (a /clear), delegate (an Agent or Task call),
    reset (the boundary rule cleared it), ended.

    The table is printed once per arm of the restart experiment: A (sessions
    left as they are), B (cleared at a successful boundary), none (outside
    the experiment). The totals above it are over every arm.

    A session's last prompt has no "done" yet and is counted as waiting, not
    as continued. A prompt before the session's first model call, the first
    of every session and the first after a /clear, has nothing to keep or
    compact and is counted apart, as before any model call.

    Below the table, the quality bounds the rule used per model: a cost
    recommendation is not a quality one. With --json, the same as an
    object."""
    from mycelium_cli import reset_shadow

    s = reset_shadow.summary(reset_shadow.read_log())
    if json_mode():
        emit_json(s)
        return
    out().print(
        f"{s['prompts']} prompts in {s['sessions']} sessions, "
        f"{s['pending']} still waiting for what the session does next, "
        f"{s['unobserved']} before any model call, "
        f"{s['origin_unknown']} of unknown origin; "
        f"{s['injected']} turns injected by the harness left out."
    )
    # One table per arm of the restart experiment (docs/adr/0119): A goes on
    # as now, B is cleared at a successful boundary, none is outside it.
    r = s["resets"]
    if r["decided"]:
        # A reset that no successor took over is the failure the
        # experiment must not hide (docs/adr/0119 section 7).
        out().print(
            f"resets decided: {r['decided']}; /clear missed: {r['missed']}; "
            f"taken over by a successor: {r['succeeded']}; "
            f"with no successor: {r['orphaned']}; successor waiting for a prompt: "
            f"{r['unprompted']}"
        )
    for arm, rows in s["arms"].items():
        table = Table("basis", "recommended", "done", "count", title=f"arm {arm}")
        for p in rows:
            table.add_row(p["basis"], str(p["recommended"]), p["done"], str(p["count"]))
        out().print(table)
    for model, q in s["quality"].items():
        out().print(
            f"[dim]{model}: quality terms null on {q['source']}; 95% upper bounds of the "
            f"failure rate, anchoring {q['anchoring_fail_upper']}, dilution "
            f"{q['dilution_fail_upper']}. A cost recommendation is not a quality one.[/dim]"
        )
