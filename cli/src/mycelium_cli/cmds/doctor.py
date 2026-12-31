"""``mycelium doctor``: what is wrong between this CLI, the server, the agent
hosts' hooks and the relay, and what to do about each.

Four properties decide its shape.

**It writes nothing.** There is no ``--fix``: a fix text names the command
or the step, and the person runs it. Whether the hooks are current is asked
by running what ``install-hooks --apply`` runs on a copy of the settings, so
the two cannot disagree.

**A check that could not look does not pass.** A server that gives no answer,
or errs, leaves the credential unknown; a hook written in a form this CLI
does not write leaves unknown what it runs; a registry that does not answer,
or a session's state file that cannot be read, leaves the relay unknown. Each
says so as a warning.

**What it prints holds no secret.** The text of an exception is never
printed, only its name: a library quotes in it what it was given, the header
with the token included. An address is printed without the user and the
password a URL can carry, and of an entry of ``hooks.log`` only which part of
the CLI wrote it.

**Only a failure sets the exit code.** ``fail`` is something that does not
work now; ``warn`` is something that will not, or that could not be checked,
or a choice the person may have made (no hooks installed).

What it does not cover: the Mycelium entries of the MCP clients on this
machine; whether a session shows on the sessions page, which the server
alone knows; and the hooks a host reads from another file than the one
``install-hooks`` writes. An error it reads in ``hooks.log`` may already be
over: the log says when a hook failed, never that it has worked since.
"""

from __future__ import annotations

import copy
import datetime as dt
import enum
import json
import os
import re
import shutil
import traceback
from collections.abc import Callable
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import Annotated, Any

import httpx
import typer
from rich.table import Table
from rich.text import Text

from agent_harness_adapters import discovery
from agent_harness_adapters.adapter import AgentHostAdapter, HostRegistryError
from agent_harness_adapters.vocabulary import HostId, LiveSession
from mycelium_cli import __version__, agent_host, methods_store, plugin_state, session_relay
from mycelium_cli.cmds import session as session_cmd
from mycelium_cli.config import Profile, config_path, load_config
from mycelium_cli.credentials import Credential, credentials_path, load_credential
from mycelium_cli.http import (
    CLIError,
    Unreachable,
    address,
    anon_client,
    authed_client,
    read_object,
    refuses_credential,
)
from mycelium_cli.ui import emit_json, json_mode, out, plain, set_json_mode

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
    UNKNOWN = "unknown"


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
    """Asked without the credential: the readiness answer is public, and with
    a token the server looks the token up first, so one whose database is gone
    errs before it can say so."""
    try:
        ready = read_object(c, "/readyz").get("status")
    except CLIError as exc:
        fix = f"check the network and base_url in {config_path()}"
        if exc.status is None:
            fix = exc.hint or fix
        elif exc.status == 429 or exc.status >= 500:
            fix = "wait and run this again; if it lasts, look at the server's logs"
        return Check("server", Status.FAIL, str(exc), fix)
    if ready != "ready":
        return Check(
            "server",
            Status.FAIL,
            f"{address(c.base_url)} answers, but not as Mycelium's API",
            f"check base_url in {config_path()}: it is the API's address, which ends in /api",
        )
    return Check("server", Status.PASS, f"{address(c.base_url)} is ready")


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


def _not_accepted(exc: CLIError) -> Check:
    """What a question asked with the credential says when it has no answer."""
    if refuses_credential(exc):
        return Check(
            "credential",
            Status.FAIL,
            f"not accepted: {exc}",
            f"{_LOGIN}, and pick a workspace you are a member of",
        )
    return Check(
        "credential",
        Status.WARN,
        f"not checked: {exc}",
        "see the server check"
        if isinstance(exc, Unreachable)
        else "run this again in a minute; if it lasts, see the server and version checks",
    )


def check_credential(c: httpx.Client, cred: Credential, now: dt.datetime) -> Check:
    try:
        me = read_object(c, "/agent/self")
    except CLIError as exc:
        return _not_accepted(exc)
    workspace = me.get("workspace")
    if not isinstance(workspace, dict) or not workspace.get("name"):
        return Check(
            "credential",
            Status.WARN,
            f"not checked: {address(c.base_url)} answers, but not as Mycelium's API",
            f"check base_url in {config_path()}: it is the API's address, which ends in /api",
        )
    message = (
        f"{cred.email or 'the stored token'} works in workspace "
        f"{workspace['name']} as {workspace.get('role')}"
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


def _hooks_disabled(adapter: AgentHostAdapter, document: dict[str, Any]) -> bool:
    return plugin_state.is_disabled_or_unreviewed(adapter, document) is not None


def check_hooks(adapter: AgentHostAdapter, executable: str) -> Check:
    """Whether the hooks in the host's settings are the ones this CLI would
    install, and run an executable that exists."""
    name = f"hooks: {adapter.display_name}"
    path = session_cmd.host_settings_path(adapter)
    claude = adapter.host_id == HostId.CLAUDE_CODE.value
    installer = "mycelium session install-hooks" + ("" if claude else f" --host {adapter.host_id}")
    install = f"{installer} --apply"
    mine = shutil.which(executable)
    run = (
        f"Run: {install}"
        if mine
        else f"this CLI has no mycelium-hook: reinstall mycelium-cli, then run: {install}"
    )
    try:
        document = plugin_state.read_settings(path)
        hooks = plugin_state.read_hooks(document, adapter, executable)
        changed = plugin_state.reconcile_hooks(copy.deepcopy(document), adapter, executable)
    except CLIError as exc:
        return Check(name, Status.FAIL, str(exc), f"repair the file, then run: {install}")
    if not hooks:
        return Check(
            name, Status.WARN, f"none in {path}: its sessions do not show in Mycelium", run
        )
    if disabled_reason := plugin_state.is_disabled_or_unreviewed(adapter, document):
        return Check(
            name,
            Status.WARN,
            f"{path} tells {adapter.display_name} to run no hook ({disabled_reason}): "
            "its sessions do not show in Mycelium",
            f"enable or review the hooks in {path} (take out disableAllHooks or set enabled: true)",
        )
    read = [h for entries in hooks.values() for h in entries if h is not None]
    gone = sorted({r.executable for r in read if r.found is None})
    if gone:
        return Check(
            name,
            Status.FAIL,
            f"no shell finds {', '.join(gone)} as {path} writes it: those hooks report nothing",
            run,
        )
    if changed and session_cmd.refusable() is not None:
        return Check(
            name,
            Status.FAIL,
            f"its sessions are not handed all that this machine has for them: in {path} "
            f"{', '.join(changed)} would change",
            run,
        )
    if changed:
        return Check(
            name,
            Status.WARN,
            f"older than this CLI in {path}: {', '.join(changed)} would change",
            run,
        )
    if unread := [event for event, entries in hooks.items() if None in entries]:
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


def _check_hosts_not_found(found: discovery.DiscoveryResult, executable: str) -> list[Check]:
    """A host is known by its command on this PATH, and it may be on another:
    a settings file with hooks of ours says that it is, or was, here."""
    looked_at = {session_cmd.host_settings_path(a) for a in found.present.values()}
    checks = []
    for adapter in found.adapters.values():
        path = session_cmd.host_settings_path(adapter)
        if path in looked_at:
            continue
        try:
            document = session_cmd.read_settings(path)
        except CLIError as exc:
            said = str(exc)
        else:
            if not session_cmd.read_hooks(document, adapter, executable):
                continue
            said = f"{path} has hooks of Mycelium's"
        checks.append(
            Check(
                f"hooks: {adapter.display_name}",
                Status.WARN,
                f"not checked: {adapter.binary_name} is not on this PATH, and {said}",
                f"run this where `{adapter.binary_name}` is found; if you removed "
                f"{adapter.display_name}, take the hooks out of {path}",
            )
        )
    return checks


def check_relay(adapter: AgentHostAdapter) -> Check:
    """Whether each live session that accepts messages has the process that
    brings them (docs/adr/0079), and whether a new one will.

    The hooks answer the second alone. A session that started before they
    were changed still waits for its messages, so the live ones are looked at
    whatever the hooks say."""
    name = "relay"
    try:
        document = session_cmd.read_settings(session_cmd.host_settings_path(adapter))
    except CLIError as exc:
        return Check(name, Status.WARN, f"not checked: {exc}", "see the hooks check")
    hooks = session_cmd.read_hooks(document, adapter, session_cmd.hook_command())
    on_start = hooks.get("SessionStart", [])
    starters = [h for h in on_start if h is not None and h.relay]
    try:
        if not starters and None not in on_start and not _any_may_accept():
            return Check(
                name,
                Status.PASS,
                "off: sessions here take no messages from the sessions page "
                "(mycelium session install-hooks --apply --relay turns it on)",
            )
    except agent_host.HookStateError as exc:
        return Check(name, Status.WARN, f"not checked: {exc}", "make it readable")
    live = _check_live_relays(adapter)
    if live.status is not Status.PASS:
        return live
    if any(h.found for h in starters) and not _hooks_disabled(adapter, document):
        return Check(name, Status.PASS, f"on, {live.message}")
    if starters:
        said = "a new session starts none: the hook that does is not run"
    elif None in on_start:
        said = (
            "not checked for new sessions: a hook on SessionStart names mycelium-hook in a form "
            "this CLI does not write, and may start it"
        )
    else:
        return Check(name, Status.PASS, f"off for new sessions, {live.message}")
    return Check(name, Status.WARN, f"{live.message}; {said}", "see the hooks check")


def _check_live_relays(adapter: AgentHostAdapter) -> Check:
    name = "relay"
    try:
        live = adapter.live_sessions()
    except HostRegistryError as exc:
        # The error's text holds what the host printed; the command shows it.
        return Check(
            name,
            Status.WARN,
            f"not checked: {adapter.display_name} does not list its sessions",
            f"see what it answers: {exc.command}",
        )
    accepting, unread = [], []
    for s in live:
        try:
            state = agent_host.load_state(s.host_ref)
        except agent_host.HookStateError:
            unread.append(s)
            continue
        if state is not None and state.accepts_messages:
            accepting.append(s)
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
    background = len(accepting) - len(placed)
    aside = f"; {background} in the background could not be checked" if background else ""
    if unread:
        aside += f"; the state file of {_names(unread)} could not be read"
    restart = (
        "restart those sessions (claude --resume keeps the conversation): "
        "a session starts its relay, and writes its state file, when it starts"
    )
    if without:
        return Check(
            name,
            Status.FAIL,
            f"messages do not reach {len(without)} of {len(placed)} sessions: "
            f"{_names(without)}{aside}",
            restart,
        )
    running = f"running for {len(placed)} live sessions{aside}"
    if unread:
        return Check(name, Status.WARN, f"not checked for all: {running}", restart)
    if background:
        return Check(
            name,
            Status.WARN,
            f"not checked for all: {running}"
            if placed
            else f"not checked: {background} sessions in the background, which have no process "
            "to look for",
            "write to one from the sessions page, which says whether the message arrived",
        )
    return Check(name, Status.PASS, running)


def _any_may_accept() -> bool:
    """Whether a session of this machine, alive or not, accepts messages: with
    none, a relay that is off has nothing to be asked about."""
    known = agent_host.all_states()
    return any(s.accepts_messages for s in known.values()) or len(known) < len(
        agent_host.state_refs()
    )


def _names(sessions: list[LiveSession]) -> str:
    return ", ".join(s.name or Path(s.cwd).name for s in sessions)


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
    except discovery.ADAPTER_FAULTS as exc:
        *_, last = traceback.extract_tb(exc.__traceback__)
        return Check(
            name,
            Status.FAIL,
            f"the check itself failed: {type(exc).__name__} at "
            f"{Path(last.filename).name}:{last.lineno}",
            "report it with the output of: mycelium --version",
        )


def _check_server_and_version(base_url: str) -> list[Check]:
    try:
        with anon_client(base_url, timeout=TIMEOUT_S) as c:
            return [
                _guarded("server", partial(check_server, c)),
                _guarded("version", partial(check_version, c)),
            ]
    except CLIError as exc:  # an address no client can be made for
        return [
            Check("server", Status.FAIL, str(exc), exc.hint),
            Check("version", Status.WARN, "not checked: no server to ask", "see the server check"),
        ]


def _check_stored_credential(base_url: str, profile: str, now: dt.datetime) -> Check:
    path = credentials_path()
    try:
        cred = load_credential(profile)
    except (OSError, ValueError) as exc:  # tomllib's error is a ValueError
        return Check(
            "credential",
            Status.FAIL,
            f"{path} could not be read ({type(exc).__name__})",
            f"repair or delete {path}, then run: mycelium auth login",
        )
    if cred is None:
        return Check("credential", Status.FAIL, "this profile is not logged in", _LOGIN)
    try:
        with authed_client(base_url, cred, timeout=TIMEOUT_S) as c:
            return check_credential(c, cred, now)
    except CLIError as exc:  # a credential, or an address, no client can be made with
        return _not_accepted(exc)


# ---------------------------------------------------------------------------
# Kit integrity checks (strictly read-only, shared plugin_state model)
# ---------------------------------------------------------------------------


def _read_json_strict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read a JSON object strictly read-only.

    Returns ``(None, None)`` when absent, ``(data, None)`` when valid, or
    ``(None, error_reason)`` when the file exists but cannot be parsed or read.
    """
    if not path.exists() and not path.is_symlink():
        return None, None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        return None, f"{path} could not be read ({type(exc).__name__})"
    except ValueError as exc:
        return None, f"{path} is invalid JSON ({type(exc).__name__})"
    if not isinstance(raw, dict):
        return None, f"{path} does not hold a JSON object"
    return raw, None


def check_kit_global_files(home: Path | None = None) -> Check:
    """Verify global user instruction files contain no product/kit text."""
    name = "kit: global instructions"
    leaks, unread = plugin_state.find_global_instruction_leaks(home)
    if unread:
        where = ", ".join(f"{p} ({err})" for p, err in unread)
        return Check(
            name,
            Status.UNKNOWN,
            f"inspection failed: could not read {where}",
            "restore read permissions on global instruction files and re-run mycelium doctor",
        )
    if leaks:
        where = ", ".join(f"{p} ({marker})" for p, marker in leaks)
        return Check(
            name,
            Status.FAIL,
            f"product text found in global user instruction file(s): {where}",
            "remove Mycelium kit instructions from global CLAUDE.md/AGENTS.md/GEMINI.md files",
        )
    return Check(name, Status.PASS, "no product text in global user instruction files")


def check_kit_plugin(adapter: AgentHostAdapter, executable: str) -> Check:
    """Audit one host's kit plugin state using the shared ``plugin_state`` model."""
    name = f"kit: {adapter.display_name}"
    path = plugin_state.host_settings_path(adapter)
    claude = adapter.host_id == HostId.CLAUDE_CODE.value
    installer = "mycelium session install-hooks" + ("" if claude else f" --host {adapter.host_id}")
    install = f"{installer} --apply"
    try:
        document = plugin_state.read_settings(path)
        audit = plugin_state.inspect_host_kit_entries(adapter, document, executable)
    except CLIError as exc:
        return Check(
            name,
            Status.UNKNOWN,
            f"inspection failed: {exc}",
            f"repair or fix permissions on {path}, then re-run mycelium doctor",
        )
    if audit.clone_paths:
        details = ", ".join(f"{exe} (in {root})" for exe, root in audit.clone_paths)
        return Check(
            name,
            Status.FAIL,
            f"hook executable points into a development git clone: {details}",
            f"install a released mycelium-cli and run: {install}",
        )
    if audit.authorless_entries:
        events = ", ".join(audit.authorless_entries)
        return Check(
            name,
            Status.FAIL,
            f"hook entry without a valid kit author/format on: {events}",
            f"replace unowned kit entries in {path} and run: {install}",
        )
    if audit.disabled_or_unreviewed is not None:
        return Check(
            name,
            Status.FAIL,
            f"plugin installed-but-unreviewed or disabled ({audit.disabled_or_unreviewed})",
            f"review and enable hooks for {adapter.display_name} in {path}",
        )
    if audit.installed_count == 0:
        return Check(
            name,
            Status.WARN,
            f"kit hooks not installed in {path}",
            f"Run: {install}",
        )
    if audit.stale_events:
        events = ", ".join(audit.stale_events)
        return Check(
            name,
            Status.FAIL,
            f"stale kit hook registration in {path}: {events} would change",
            f"Run: {install}",
        )
    if audit.lacking_capabilities:
        lacking = ", ".join(audit.lacking_capabilities)
        return Check(
            name,
            Status.PASS,
            f"installed and current (unsupported host capabilities: {lacking})",
        )
    return Check(name, Status.PASS, f"installed and current in {path}")


def check_methods_cache(*, now: dt.datetime | None = None) -> Check:
    """Audit the local methods cache, health ledger, and credential read-only."""
    name = "kit: methods release"
    active_raw, active_err = _read_json_strict(Path(methods_store.active_path()))
    if active_err is not None:
        return Check(
            name,
            Status.UNKNOWN,
            f"inspection failed: {active_err}",
            "inspect or remove the corrupted active.json and run mycelium methods sync",
        )
    health_raw, health_err = _read_json_strict(Path(methods_store.health_path()))
    if health_err is not None:
        return Check(
            name,
            Status.UNKNOWN,
            f"inspection failed: {health_err}",
            "inspect or remove the corrupted health.json and re-run mycelium doctor",
        )
    cred_raw, cred_err = _read_json_strict(Path(methods_store.credential_path()))
    if cred_err is not None:
        return Check(
            name,
            Status.UNKNOWN,
            f"inspection failed: {cred_err}",
            "repair or replace methods_credential.json and run mycelium auth login",
        )

    faults = (health_raw or {}).get("faults")
    if isinstance(faults, dict) and faults:
        kinds = ", ".join(sorted(str(k) for k in faults))
        return Check(
            name,
            Status.FAIL,
            f"methods engine fault(s) recorded: {kinds}",
            "run: mycelium methods status --json",
        )

    status = str((active_raw or {}).get("status") or "none")
    release_sha = (active_raw or {}).get("release_sha256")
    rel_root = Path(methods_store.releases_dir())
    cached_dirs: list[str] = []
    if rel_root.exists():
        try:
            cached_dirs = [p.name for p in rel_root.iterdir() if p.is_dir()]
        except OSError as exc:
            return Check(
                name,
                Status.UNKNOWN,
                f"inspection failed: could not list {rel_root} ({type(exc).__name__})",
                f"restore read permissions on {rel_root}",
            )

    if status in ("withdrawn", "stopped"):
        if release_sha or cached_dirs:
            return Check(
                name,
                Status.FAIL,
                f"{status} methods release still cached locally",
                "run: mycelium methods sync",
            )
        return Check(
            name,
            Status.WARN,
            f"methods release was {status}; no release is active",
            "activate a new release in Mycelium if you want personal methods",
        )
    if status == "unverified":
        since = (active_raw or {}).get("unverified_since") or "an unknown time"
        return Check(
            name,
            Status.FAIL,
            f"active release is unverified since {since} (release scripts disabled)",
            "Run: mycelium auth login",
        )
    if status == "disabled":
        return Check(name, Status.PASS, "methods delivery intentionally disabled")

    now_ts = (now or dt.datetime.now(dt.UTC)).timestamp()
    expiry_warn = methods_store.credential_expiry_warning(cred_raw, now_ts=now_ts)

    if status == "verified":
        if not isinstance(release_sha, str) or not release_sha:
            return Check(
                name,
                Status.FAIL,
                "active.json reports verified with no release digest",
                "run: mycelium methods sync",
            )
        bundle_file = rel_root / release_sha / "bundle.json"
        bundle_raw, bundle_err = _read_json_strict(bundle_file)
        if bundle_err is not None or bundle_raw is None:
            return Check(
                name,
                Status.FAIL,
                f"active release {release_sha[:12]} cache missing or unreadable",
                "run: mycelium methods sync",
            )
        from agent_harness_adapters.evaluator import Bundle, BundleError

        try:
            Bundle(bundle_raw)
        except BundleError as exc:
            return Check(
                name,
                Status.FAIL,
                f"active release {release_sha[:12]} has invalid schema ({exc})",
                "activate a schema-4 release or run: mycelium methods sync",
            )
        if expiry_warn and "expired" in expiry_warn.lower():
            return Check(name, Status.FAIL, expiry_warn, "Run: mycelium auth login")
        if expiry_warn:
            return Check(name, Status.WARN, expiry_warn, "Run: mycelium auth login")
        return Check(name, Status.PASS, f"active verified release {release_sha[:12]}")

    if expiry_warn and "expired" in expiry_warn.lower():
        return Check(name, Status.FAIL, expiry_warn, "Run: mycelium auth login")
    if expiry_warn:
        return Check(name, Status.WARN, expiry_warn, "Run: mycelium auth login")
    return Check(name, Status.PASS, "healthy: zero active methods releases")


def examine() -> list[Check]:
    now = dt.datetime.now(dt.UTC)
    try:
        cfg = load_config()
    except (OSError, ValueError) as exc:  # tomllib's error is a ValueError
        # Without it there is no address to ask; the checks of this machine
        # still run.
        checks = [
            Check(
                "configuration",
                Status.FAIL,
                f"{config_path()} could not be read ({type(exc).__name__})",
                f"repair or delete {config_path()}, then run: mycelium auth login",
            )
        ]
    else:
        base_url = cfg.profiles.get(cfg.current_profile, Profile()).base_url
        credential = partial(_check_stored_credential, base_url, cfg.current_profile, now)
        checks = [
            *_check_server_and_version(base_url),
            _guarded("credential", credential),
        ]

    found = discovery.discover_hosts()
    for error in found.errors:
        checks.append(
            Check(
                f"hooks: {error.source}",
                Status.FAIL,
                f"its adapter did not load ({error.error.partition(':')[0]})",
                "reinstall mycelium-cli, or remove the package that provides the adapter",
            )
        )
    command = session_cmd.hook_command()
    for adapter in found.present.values():
        checks.append(
            _guarded(f"hooks: {adapter.display_name}", partial(check_hooks, adapter, command))
        )
        checks.append(
            _guarded(f"kit: {adapter.display_name}", partial(check_kit_plugin, adapter, command))
        )
        if adapter.capabilities.wake:
            checks.append(_guarded("relay", partial(check_relay, adapter)))
    unfound = _check_hosts_not_found(found, command)
    checks.extend(unfound)
    if not found.present and not unfound:
        checks.append(
            Check(
                "hooks", Status.PASS, "no agent host on this machine, so there is none to install"
            )
        )
    checks.append(_guarded("kit: global instructions", check_kit_global_files))
    checks.append(_guarded("kit: methods release", partial(check_methods_cache, now=now)))
    checks.append(_guarded("hooks log", partial(check_log, now)))
    return checks


_COLOUR = {
    Status.PASS: "green",
    Status.WARN: "yellow",
    Status.FAIL: "red",
    Status.UNKNOWN: "magenta",
}


def doctor(
    json: Annotated[
        bool, typer.Option("--json", help="Emit the checks as JSON (same as the global --json).")
    ] = False,
) -> None:
    """Say what is wrong between this CLI, the server, your agents' hooks and
    the relay, and what to do about each. It changes nothing.

    Exits 1 when a check fails or cannot be inspected; warnings keep exit 0."""
    if json:
        set_json_mode(True)
    checks = examine()
    failed = any(c.status in (Status.FAIL, Status.UNKNOWN) for c in checks)
    if json_mode():
        emit_json({"ok": not failed, "checks": [asdict(c) for c in checks]})
    else:
        # A grid, so that a long message wraps under itself and not under the
        # names.
        table = Table.grid(padding=(0, 2))
        for c in checks:
            said = plain(c.message)
            if c.fix:
                said.append_text(plain(f"\n{c.fix}", "dim"))
            table.add_row(Text(c.status.value, style=_COLOUR[c.status]), plain(c.name), said)
        out().print(table)
    if failed:
        raise typer.Exit(1)
