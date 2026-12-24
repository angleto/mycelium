"""``mycelium doctor``: what is wrong between this CLI, the server, the agent
hosts' hooks and the relay, and what to do about each.

Three properties decide its shape.

**It writes nothing.** There is no ``--fix``: a fix text names the command
or the step, and the person runs it. Whether the hooks are current is asked
by running what ``install-hooks --apply`` runs on a copy of the settings, so
the two cannot disagree.

**A check that could not look does not pass.** A server that gives no answer
leaves the credential unknown, a registry that does not answer leaves the
relay unknown, and both say so as a warning.

**Only a failure sets the exit code.** ``fail`` is something that does not
work now; ``warn`` is something that will not, or that could not be checked,
or a choice the person may have made (no hooks installed).

What it does not cover: the Mycelium entries of the MCP clients on this
machine, and whether a session shows on the sessions page, which the server
alone knows. An error it reads in ``hooks.log`` may already be over: the log
says when a hook failed, never that it has worked since.
"""

from __future__ import annotations

import copy
import datetime as dt
import enum
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import Annotated, Any

import httpx
import typer
from rich.table import Table
from rich.text import Text

from mycelium_cli import __version__, agent_host, hook_entry, session_relay
from mycelium_cli.agent_host import AgentHostAdapter
from mycelium_cli.cmds import session as session_cmd
from mycelium_cli.config import Profile, config_path, load_config
from mycelium_cli.credentials import Credential, load_credential
from mycelium_cli.http import (
    AuthRequired,
    CLIError,
    Unreachable,
    anon_client,
    authed_client,
    read_object,
)
from mycelium_cli.ui import emit_json, json_mode, out, set_json_mode

#: How far back an error in the hooks' log is news.
LOG_WINDOW = dt.timedelta(hours=24)

#: A token this close to its end is said before it stops working.
EXPIRY_NOTICE = dt.timedelta(days=7)

#: How long each of the three questions to the server waits.
TIMEOUT_S = 5.0

_LOGIN = "Run: mycelium auth login"
_RELEASE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_LOG_LINE = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d) (.*)")
#: What an entry of the log begins with: the event or the part of the CLI, or
#: the name of the exception. What follows is an exception's text.
_LOG_KIND = re.compile(r"((?:relay: |reset shadow: )?[^:]{1,60}):")


class Status(enum.StrEnum):
    PASS = "pass"  # noqa: S105  # the name of an outcome, not a password
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    status: Status
    message: str
    #: What to do; None only when there is nothing to do.
    fix: str | None = None


# ---------------------------------------------------------------------------
# The server and the credential
# ---------------------------------------------------------------------------


def check_server(c: httpx.Client) -> Check:
    try:
        ready = read_object(c, "/readyz").get("status")
    except CLIError as exc:
        fix = exc.hint or (
            f"check the network and base_url in {config_path()}"
            if isinstance(exc, Unreachable)
            else "wait and run this again; if it lasts, look at the server's logs"
        )
        return Check("server", Status.FAIL, str(exc), fix)
    if ready != "ready":
        return Check(
            "server",
            Status.FAIL,
            f"{c.base_url} answers, but not as Mycelium's API",
            f"check base_url in {config_path()}: it is the API's address, which ends in /api",
        )
    return Check("server", Status.PASS, f"{c.base_url} is ready")


def check_version(c: httpx.Client, cli: str = __version__) -> Check:
    """The release numbers, compared as numbers. A build between two
    releases (``2.6.5.dev146``) comes before the release it names."""
    try:
        server = str(read_object(c, "/buildinfo").get("version") or "unknown")
    except CLIError as exc:
        return Check("version", Status.WARN, f"not checked: {exc}", "see the server check")
    both = f"CLI {cli}, server {server}"
    mine, theirs = _RELEASE.match(cli), _RELEASE.match(server)
    if cli == server:
        return Check("version", Status.PASS, both)
    if mine is None or theirs is None or cli.startswith("0.0.0"):
        return Check(
            "version",
            Status.WARN,
            f"{both}: a development build, which cannot be compared",
            "nothing, if you are running from a checkout; else install a release of the CLI",
        )
    a, b = (tuple(int(n) for n in m.groups()) for m in (mine, theirs))
    if a < b or (a == b and ".dev" in cli):
        return Check(
            "version",
            Status.WARN,
            f"{both}: the CLI is older",
            "upgrade mycelium-cli the way it was installed, then run: "
            "mycelium session install-hooks --apply",
        )
    if a == b:
        return Check("version", Status.PASS, both)
    return Check(
        "version",
        Status.WARN,
        f"{both}: the CLI is newer, and may call what this server does not have",
        "deploy the server's matching release, or install the CLI of the server's",
    )


def check_credential(c: httpx.Client, cred: Credential | None, now: dt.datetime) -> Check:
    if cred is None:
        return Check("credential", Status.FAIL, "this profile is not logged in", _LOGIN)
    try:
        me = read_object(c, "/agent/self")
    except Unreachable as exc:
        return Check("credential", Status.WARN, f"not checked: {exc}", "see the server check")
    except AuthRequired as exc:
        return Check("credential", Status.FAIL, f"the server refuses it: {exc}", _LOGIN)
    except CLIError as exc:
        return Check(
            "credential",
            Status.FAIL,
            f"the server does not answer for it: {exc}",
            exc.hint or f"{_LOGIN}, and pick a workspace you are a member of",
        )
    workspace = me.get("workspace") or {}
    message = (
        f"{cred.email or 'the stored token'} works in workspace "
        f"{workspace.get('name')} as {workspace.get('role')}"
    )
    ends = (me.get("token") or {}).get("expires_at")
    if ends:
        at = dt.datetime.fromisoformat(str(ends))
        if at - now < EXPIRY_NOTICE:
            return Check(
                "credential",
                Status.WARN,
                f"{message}, until {at.astimezone():%Y-%m-%d %H:%M}",
                _LOGIN,
            )
    return Check("credential", Status.PASS, message)


# ---------------------------------------------------------------------------
# The hooks and the relay
# ---------------------------------------------------------------------------


def _hook_entries(document: dict[str, Any], adapter: AgentHostAdapter) -> list[dict[str, Any]]:
    events = document.get(adapter.hooks_key)
    return (
        [h for entries in events.values() for h in session_cmd.our_hooks(entries)]
        if isinstance(events, dict)
        else []
    )


def check_hooks(adapter: AgentHostAdapter, executable: str) -> Check:
    """Whether the hooks in the host's settings are the ones this CLI would
    install, and run an executable that exists."""
    name = f"hooks: {adapter.display_name}"
    path = session_cmd.host_settings_path(adapter)
    claude = adapter.host_id == agent_host.HostId.CLAUDE_CODE.value
    installer = "mycelium session install-hooks" + ("" if claude else f" --host {adapter.host_id}")
    install = f"{installer} --apply"
    mine = shutil.which(executable)
    run = (
        f"Run: {install}"
        if mine
        else f"this CLI has no mycelium-hook: reinstall mycelium-cli, then run: {install}"
    )
    try:
        document = session_cmd.read_settings(path)
        entries = _hook_entries(document, adapter)
        changed = session_cmd.merge_host_hooks(copy.deepcopy(document), adapter, executable)
    except CLIError as exc:
        return Check(name, Status.FAIL, str(exc), f"repair the file, then run: {install}")
    if not entries:
        return Check(
            name, Status.WARN, f"none in {path}: its sessions do not show in Mycelium", run
        )
    if claude and document.get("disableAllHooks") is True:
        return Check(
            name,
            Status.WARN,
            f"{path} tells {adapter.display_name} to run no hook (disableAllHooks): "
            "its sessions do not show in Mycelium",
            f'take "disableAllHooks" out of {path}, unless you want no hook to run',
        )
    read = [r for h in entries if (r := hook_entry.read(h, executable)) is not None]
    gone = sorted({r.executable for r in read if r.found is None})
    if gone:
        return Check(
            name,
            Status.FAIL,
            f"no shell finds {', '.join(gone)} as {path} writes it: those hooks report nothing",
            run,
        )
    if changed:
        return Check(
            name,
            Status.WARN,
            f"older than this CLI in {path}: {', '.join(changed)} would change",
            run,
        )
    if unread := session_cmd.unread_hooks(document, adapter, executable):
        return Check(
            name,
            Status.WARN,
            f"not checked on {', '.join(unread)}: a hook in {path} names mycelium-hook in a form "
            "this CLI does not write, so what it runs is not known",
            f"if it is there to report the session, take it out and run: {install}; if it does "
            f"something else, leave it, and see that what `{installer}` prints for that event is "
            "beside it",
        )
    others = sorted(
        {r.found for r in read if r.found and not (mine and os.path.samefile(r.found, mine))}
    )
    if others:
        return Check(
            name,
            Status.WARN,
            f"they run {', '.join(others)}, another installation than this CLI's "
            f"({mine or 'which has no mycelium-hook'})",
            f"keep one installation, or write the one to use in {path}",
        )
    return Check(name, Status.PASS, f"current in {path}")


def check_relay(adapter: AgentHostAdapter) -> Check:
    """Whether each live session that accepts messages has the process that
    brings them (docs/adr/0079)."""
    name = "relay"
    try:
        document = session_cmd.read_settings(session_cmd.host_settings_path(adapter))
    except CLIError as exc:
        return Check(name, Status.WARN, f"not checked: {exc}", "see the hooks check")
    # By the text: an entry whose form is not read may start the relay too,
    # and the sessions below say whether it did.
    on = any(session_cmd.RELAY_FLAG in str(h["command"]) for h in _hook_entries(document, adapter))
    if not on:
        return Check(
            name,
            Status.PASS,
            "off: sessions here take no messages from the sessions page "
            "(mycelium session install-hooks --apply --relay turns it on)",
        )
    try:
        live = adapter.live_sessions()
    except agent_host.HostRegistryError as exc:
        # The error's text holds what the host printed; the command shows it.
        return Check(
            name,
            Status.WARN,
            f"not checked: {adapter.display_name} does not list its sessions",
            f"see what it answers: {exc.command}",
        )
    states = {s.host_ref: agent_host.load_state(s.host_ref) for s in live}
    accepting = [s for s in live if (st := states[s.host_ref]) and st.accepts_messages]
    # The registry gives a background session no process, which is what a
    # relay is known by.
    placed = [s for s in accepting if s.pid is not None]
    try:
        without = [s for s in placed if s.pid is not None and not session_relay.serving(s.pid)]
    except OSError as exc:
        return Check(
            name,
            Status.WARN,
            f"not checked: the relays' locks could not be read ({exc.strerror})",
            f"make {agent_host.log_path().parent / 'relay'} readable",
        )
    unknown = len(accepting) - len(placed)
    aside = f"; {unknown} in the background could not be checked" if unknown else ""
    if without:
        names = ", ".join(s.name or Path(s.cwd).name for s in without)
        return Check(
            name,
            Status.FAIL,
            f"messages do not reach {len(without)} of {len(placed)} sessions: {names}{aside}",
            "restart those sessions (claude --resume keeps the conversation): "
            "a session starts its relay when it starts",
        )
    if unknown and not placed:
        return Check(
            name,
            Status.WARN,
            f"not checked: {unknown} sessions in the background, which have no process to look for",
            "write to one from the sessions page, which says whether the message arrived",
        )
    return Check(name, Status.PASS, f"on, running for {len(placed)} live sessions{aside}")


def check_log(now: dt.datetime) -> Check:
    """The hooks never fail the session they observe: they write here."""
    path = agent_host.log_path()
    name = "hooks log"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return Check(name, Status.PASS, "no error was ever written")
    except OSError as exc:
        return Check(name, Status.WARN, f"not checked ({exc.strerror})", f"make {path} readable")
    recent: list[tuple[dt.datetime, str]] = []
    for line in lines:
        m = _LOG_LINE.fullmatch(line)
        if m is None:
            continue  # a traceback's lines belong to the entry above them
        try:
            at = dt.datetime.fromisoformat(m[1]).astimezone()  # written in local time
        except (ValueError, OverflowError):
            continue  # no date the log wrote: a line of the entry above, too
        if now - at <= LOG_WINDOW:
            recent.append((at, m[2]))
    hours = int(LOG_WINDOW.total_seconds() // 3600)
    if not recent:
        return Check(name, Status.PASS, f"no error in the last {hours} hours")
    at, last = recent[-1]
    kind = _LOG_KIND.match(last)
    return Check(
        name,
        Status.WARN,
        f"{len(recent)} errors in the last {hours} hours; the last at {at:%H:%M}"
        + (f", {kind[1]}" if kind else ""),
        f"read {path}; a timeout that did not come back needs nothing",
    )


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


def _guarded(name: str, check: Callable[[], Check]) -> Check:
    """One check's fault is that check's result, never the end of the others."""
    try:
        return check()
    except agent_host.ADAPTER_FAULTS as exc:
        return Check(
            name,
            Status.FAIL,
            f"the check itself failed: {type(exc).__name__}: {exc}",
            "report it with the output of: mycelium --version",
        )


def examine() -> list[Check]:
    now = dt.datetime.now(dt.UTC)
    try:
        cfg = load_config()
        prof = cfg.profiles.get(cfg.current_profile, Profile())
        cred = load_credential(cfg.current_profile)
    except (OSError, ValueError) as exc:
        # tomllib's error is a ValueError. Without it there is no address to
        # ask; the checks of this machine still run.
        checks = [
            Check(
                "configuration",
                Status.FAIL,
                f"could not be read: {exc}",
                f"repair the files in {config_path().parent}, or log in again",
            )
        ]
    else:

        def ask(c: httpx.Client) -> list[Check]:
            return [
                _guarded("server", partial(check_server, c)),
                _guarded("credential", partial(check_credential, c, cred, now)),
                _guarded("version", partial(check_version, c)),
            ]

        if cred is None:
            with anon_client(prof.base_url, timeout=TIMEOUT_S) as anon:
                checks = ask(anon)
        else:
            with authed_client(prof.base_url, cred, timeout=TIMEOUT_S) as authed:
                checks = ask(authed)

    found = agent_host.discover_hosts()
    for error in found.errors:
        checks.append(
            Check(
                f"hooks: {error.source}",
                Status.FAIL,
                f"its adapter did not load: {error.error}",
                "reinstall mycelium-cli, or remove the package that provides the adapter",
            )
        )
    command = session_cmd.hook_command()
    for adapter in found.present.values():
        checks.append(
            _guarded(f"hooks: {adapter.display_name}", partial(check_hooks, adapter, command))
        )
        if adapter.capabilities.wake:
            checks.append(_guarded("relay", partial(check_relay, adapter)))
    if not found.present:
        checks.append(
            Check(
                "hooks", Status.PASS, "no agent host on this machine, so there is none to install"
            )
        )
    checks.append(_guarded("hooks log", partial(check_log, now)))
    return checks


_COLOUR = {Status.PASS: "green", Status.WARN: "yellow", Status.FAIL: "red"}


def doctor(
    json: Annotated[
        bool, typer.Option("--json", help="Emit the checks as JSON (same as the global --json).")
    ] = False,
) -> None:
    """Say what is wrong between this CLI, the server, your agents' hooks and
    the relay, and what to do about each. It changes nothing.

    Exits 1 when a check fails; a warning does not change the exit code."""
    if json:
        set_json_mode(True)
    checks = examine()
    failed = any(c.status is Status.FAIL for c in checks)
    if json_mode():
        emit_json({"ok": not failed, "checks": [asdict(c) for c in checks]})
    else:
        # A grid, so that a long message wraps under itself and not under the
        # names.
        table = Table.grid(padding=(0, 2))
        for c in checks:
            said = Text(c.message)
            if c.fix:
                said.append(f"\n{c.fix}", style="dim")
            table.add_row(Text(c.status.value, style=_COLOUR[c.status]), Text(c.name), said)
        out().print(table)
    if failed:
        raise typer.Exit(1)
