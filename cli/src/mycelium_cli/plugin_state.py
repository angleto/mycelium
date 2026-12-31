"""Shared model of expected host/plugin hook state (task 1daac1b9).

Both ``mycelium session install-hooks`` / ``uninstall-hooks`` and
``mycelium doctor`` read this single module so they agree on where each host
stores hooks, which entries belong to the kit, how updates reconcile in place
without duplicating entries, how uninstallation removes only kit-owned entries,
and how atomic writes survive mid-install interruptions.

This module is intentionally NOT imported on the ``session_hook`` fast path.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import sys
import tempfile
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_harness_adapters import discovery
from agent_harness_adapters.adapter import AgentHostAdapter, DeliveringHost
from agent_harness_adapters.delivery import ToolKind
from agent_harness_adapters.registration import Delivering
from agent_harness_adapters.vocabulary import HostId
from mycelium_cli import delivering, hook_entry
from mycelium_cli.http import CLIError

#: Global instruction files the installer must never write or overwrite.
FORBIDDEN_INSTRUCTION_FILES = frozenset({"claude.md", "agents.md", "gemini.md"})

#: Conventional global user instruction file paths audited read-only by doctor.
GLOBAL_INSTRUCTION_PATHS: tuple[str, ...] = (
    "~/.claude/CLAUDE.md",
    "~/.codex/AGENTS.md",
    "~/.gemini/GEMINI.md",
)

#: Markers identifying kit/product text that must not live in global instruction files.
PRODUCT_TEXT_MARKERS: tuple[str, ...] = (
    "mycelium-hook",
    "mycelium session install-hooks",
    "mycelium methods",
    "<!-- mycelium:",
)

#: Prefix for sibling temporary files written before atomic ``os.replace``.
TEMP_PREFIX = ".mycelium-settings-"

#: Ownership key used by hosts that group hooks under a named key.
OWNER_KEYS: Mapping[str, str] = {
    HostId.AGY.value: "mycelium",
}


@dataclass(frozen=True)
class HostPluginSpec:
    """Expected installation metadata for one supported agent host."""

    host_id: str
    settings_path_template: str
    requires_review: bool
    review_note: str


HOST_SPECS: Mapping[str, HostPluginSpec] = {
    HostId.CLAUDE_CODE.value: HostPluginSpec(
        host_id=HostId.CLAUDE_CODE.value,
        settings_path_template="~/.claude/settings.json",
        requires_review=False,
        review_note="",
    ),
    HostId.CODEX.value: HostPluginSpec(
        host_id=HostId.CODEX.value,
        settings_path_template="~/.codex/hooks.json",
        requires_review=True,
        review_note=(
            "Codex may keep new or updated hooks pending review until you approve them in Codex."
        ),
    ),
    HostId.GEMINI_CLI.value: HostPluginSpec(
        host_id=HostId.GEMINI_CLI.value,
        settings_path_template="~/.gemini/settings.json",
        requires_review=False,
        review_note="",
    ),
    HostId.AGY.value: HostPluginSpec(
        host_id=HostId.AGY.value,
        settings_path_template="~/.gemini/config/hooks.json",
        requires_review=True,
        review_note=(
            "Antigravity requires reviewing new or updated hooks before they run "
            "(installed-but-unreviewed until approved or enabled)."
        ),
    ),
}


def spec_for(adapter: AgentHostAdapter) -> HostPluginSpec:
    """Return the :class:`HostPluginSpec` for ``adapter``."""
    return HOST_SPECS.get(adapter.host_id, HOST_SPECS[HostId.CLAUDE_CODE.value])


def host_settings_path(adapter: AgentHostAdapter) -> Path:
    """The file the host reads its hooks from."""
    return Path(spec_for(adapter).settings_path_template).expanduser()


def is_forbidden_instruction_file(path: Path) -> bool:
    """True when ``path`` names a global user instruction file (CLAUDE.md, etc.)."""
    return path.name.lower() in FORBIDDEN_INSTRUCTION_FILES


def development_clone_root(executable: str) -> Path | None:
    """Return the enclosing git checkout root if ``executable`` lives inside one.

    Bare command names are checked only after ``shutil.which`` resolves them;
    non-existent paths outside any git checkout return ``None``.
    """
    raw = executable.strip()
    if not raw:
        return None
    if os.sep not in raw:
        found = shutil.which(raw)
        if not found:
            return None
        candidate = Path(found)
    else:
        candidate = Path(raw).expanduser()
    resolved = candidate.resolve(strict=False)
    for parent in (resolved.parent, *resolved.parent.parents):
        dot_git = parent / ".git"
        if dot_git.is_file() or (dot_git / "HEAD").is_file():
            return parent
    return None


def validate_install_target(path: Path, executable: str) -> None:
    """Refuse writing global instruction files or registering a dev git clone."""
    if is_forbidden_instruction_file(path):
        raise CLIError(
            f"refusing to write hooks into instruction file {path}; "
            "pass a host settings/hooks JSON file instead"
        )
    if os.sep in executable or (os.altsep and os.altsep in executable):
        clone = development_clone_root(executable)
        if clone is not None:
            raise CLIError(
                f"refusing to register hook executable inside git checkout {clone}: {executable}"
            )


def hook_command() -> str:
    """This CLI's own ``mycelium-hook``: a path not inside a git checkout,
    falling back to bare ``mycelium-hook`` when only a checkout copy exists."""
    path_env = os.environ.get("PATH", "")
    for entry in path_env.split(os.pathsep):
        if not entry:
            continue
        candidate = os.path.abspath(os.path.join(entry, hook_entry.MARK))
        if (
            os.path.isfile(candidate)
            and os.access(candidate, os.X_OK)
            and development_clone_root(candidate) is None
        ):
            return candidate
    beside = Path(sys.argv[0]).resolve().parent / hook_entry.MARK
    if beside.exists() and development_clone_root(str(beside)) is None:
        return str(beside)
    return hook_entry.MARK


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


def wanted_hooks(
    adapter: AgentHostAdapter, executable: str, *, relay: bool = False
) -> dict[str, Any]:
    """The hooks a host is to have, by event, from the one table its adapter holds."""
    return _hooks(adapter, executable, relay=relay, kinds=refusable())


def our_hooks(entries: Any) -> Iterator[dict[str, Any]]:
    """The hook entries under one event that name ``mycelium-hook``, whatever
    the host nests them in."""
    if isinstance(entries, list):
        for e in entries:
            yield from our_hooks(e)
    elif isinstance(entries, dict):
        if hook_entry.names(entries):
            yield entries
        yield from our_hooks(entries.get("hooks"))


def _read(entries: Any, executable: str) -> list[hook_entry.HookCommand | None]:
    return [hook_entry.read(h, executable) for h in our_hooks(entries)]


def read_hooks(
    document: dict[str, Any], adapter: AgentHostAdapter, executable: str
) -> dict[str, list[hook_entry.HookCommand | None]]:
    """What the entries of a host's settings that name ``mycelium-hook`` run,
    by event; None for one whose form this CLI does not write."""
    events = document.get(adapter.hooks_key)
    found = {
        event: _read(entries, executable)
        for event, entries in (events.items() if isinstance(events, dict) else ())
    }
    return {event: hooks for event, hooks in found.items() if hooks}


def is_disabled_or_unreviewed(adapter: AgentHostAdapter, document: dict[str, Any]) -> str | None:
    """Return a concise diagnostic when hooks are installed but disabled or
    marked unreviewed by the host configuration, else ``None``."""
    if adapter.host_id == HostId.CLAUDE_CODE.value and document.get("disableAllHooks") is True:
        return "disableAllHooks is true"
    section = document.get(adapter.hooks_key)
    if (
        adapter.host_id == HostId.AGY.value
        and isinstance(section, dict)
        and section.get("enabled") is False
    ):
        return "mycelium hook block is disabled (enabled: false; installed but unreviewed/off)"
    return None


def _repoint(entries: Any, executable: str) -> bool:
    """Make the entries of ours that run a deleted executable run this one."""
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
) -> Iterator[tuple[_Job, dict[str, Any], dict[str, Any] | None]]:
    """Yield ``(job, hook_entry, wrapper_group_or_none)`` for owned entries."""
    if isinstance(entries, list):
        for e in entries:
            yield from _jobs(e, executable, matcher)
    elif isinstance(entries, dict):
        if hook_entry.names(entries) and (ours := hook_entry.read(entries, executable)):
            delivers = ours.mode is hook_entry.Mode.DELIVER
            yield (ours.mode, ours.asked.copy, matcher if delivers else None), entries, None
        inner = entries.get("hooks")
        if isinstance(inner, list):
            group_matcher = entries.get("matcher")
            for child in inner:
                if (
                    isinstance(child, dict)
                    and hook_entry.names(child)
                    and (ours := hook_entry.read(child, executable))
                ):
                    delivers = ours.mode is hook_entry.Mode.DELIVER
                    yield (
                        (ours.mode, ours.asked.copy, group_matcher if delivers else None),
                        child,
                        entries,
                    )
                else:
                    yield from _jobs(child, executable, group_matcher)


def _without(entries: list[Any], gone: list[dict[str, Any]]) -> list[Any]:
    """The entries under one event minus ``gone``, dropping emptied groups."""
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


def _sync_entry_in_place(
    existing: dict[str, Any],
    template: dict[str, Any],
    executable: str,
    *,
    preserve_relay: bool,
) -> bool:
    """Update ``existing`` to match ``template`` in place while preserving a
    valid installed executable, extra host options (e.g. ``--host``), and
    (optionally) the existing ``--relay`` flag."""
    ours = hook_entry.read(existing, executable)
    want = hook_entry.read(template, executable)
    if ours is None or want is None:
        return False
    can_repoint = shutil.which(executable) is not None
    chosen_exec = executable if (ours.found is None and can_repoint) else ours.executable
    # Preserve existing options (such as ``--host claude_code``) when keeping
    # the same job; only add missing template options.
    options = list(ours.options)
    for opt in want.options:
        if opt == hook_entry.RELAY_FLAG and not preserve_relay:
            continue
        if opt not in options:
            options.append(opt)
    desired = dict(template)
    desired["command"] = hook_entry.HookCommand(chosen_exec, tuple(options)).spelled()
    if existing == desired:
        return False
    existing.clear()
    existing.update(desired)
    return True


def _reconcile_event(
    current: list[Any],
    wanted: list[Any],
    executable: str,
    *,
    delivers: bool,
) -> list[Any] | None:
    """Reconcile one event's entries in place, deduplicating repeated owned
    entries and replacing obsolete modes. Returns ``None`` when unchanged."""
    if None in _read(current, executable):
        return None
    here = list(_jobs(current, executable))
    wanted_jobs: dict[_Job, tuple[dict[str, Any], dict[str, Any] | None]] = {
        job: (entry, group) for job, entry, group in _jobs(wanted, executable)
    }
    replaced = {hook_entry.Mode.DELIVER, *([hook_entry.Mode.ATTENTION] if delivers else [])}
    seen_jobs: set[_Job] = set()
    gone: list[dict[str, Any]] = []
    updated = False
    was: list[hook_entry.HookCommand] = []

    for job, entry, group in here:
        if job in seen_jobs:
            # Deduplicate repeated owned entries left by older append-only installs.
            gone.append(entry)
            continue
        if job in wanted_jobs:
            seen_jobs.add(job)
            want_entry, want_group = wanted_jobs[job]
            if _sync_entry_in_place(entry, want_entry, executable, preserve_relay=True):
                updated = True
            if group is not None and want_group is not None:
                for key in ("matcher",):
                    if key in want_group and group.get(key) != want_group.get(key):
                        group[key] = want_group[key]
                        updated = True
            continue
        if job[0] in replaced:
            if (cmd := hook_entry.read(entry, executable)) is not None:
                was.append(cmd)
            gone.append(entry)

    missing_jobs = [job for job in wanted_jobs if job not in seen_jobs]
    added: list[Any] = []
    for w in wanted:
        w_jobs = [job for job, _, _ in _jobs(w, executable)]
        if w_jobs and any(j in missing_jobs for j in w_jobs):
            added.append(w)

    if not gone and not added and not updated:
        return None

    for entry in our_hooks(added) if was else ():
        ours = hook_entry.read(entry, executable)
        if ours is None:
            continue
        options = ours.options
        if ours.opens and not ours.relay and any(w.relay for w in was):
            options = (*options, hook_entry.RELAY_FLAG)
        entry["command"] = hook_entry.HookCommand(was[0].executable, options).spelled()

    return [*_without(current, gone), *added]


def reconcile_hooks(
    document: dict[str, Any],
    adapter: AgentHostAdapter,
    executable: str,
    *,
    relay: bool | None = None,
) -> list[str]:
    """Reconcile ``document`` to the expected host hook state, updating owned
    entries in place, removing duplicates/obsolete owned modes, and preserving
    unrelated user hooks and custom wrappers. Returns the events changed."""
    hooks = document.setdefault(adapter.hooks_key, {})
    if not isinstance(hooks, dict):
        raise CLIError(f"{adapter.hooks_key!r} is not a JSON object")
    changed = [event for event, entries in hooks.items() if _repoint(entries, executable)]
    kinds = refusable()
    wanted = _hooks(adapter, executable, relay=bool(relay), kinds=kinds)
    other = _hooks(adapter, executable, relay=False, kinds=() if kinds is None else None)
    for event in dict.fromkeys((*wanted, *other)):
        current = hooks.get(event, [])
        if not isinstance(current, list):
            raise CLIError(f"{event!r} under {adapter.hooks_key!r} is not a JSON array")
        formed = _reconcile_event(
            current, wanted.get(event, []), executable, delivers=kinds is not None
        )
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


@dataclass(frozen=True)
class UninstallResult:
    """Outcome of removing kit-owned hooks from a host configuration document."""

    removed_events: list[str]
    unread_events: list[str]

    @property
    def changed(self) -> bool:
        return bool(self.removed_events)


def uninstall_hooks(
    document: dict[str, Any],
    adapter: AgentHostAdapter,
    executable: str,
) -> UninstallResult:
    """Remove all and only kit-owned hook entries from ``document``.

    Preserves unrelated user hooks, unrelated events, unrelated top-level
    settings, and unread custom wrappers that mention ``mycelium-hook``.
    """
    hooks = document.get(adapter.hooks_key)
    if hooks is None:
        return UninstallResult(removed_events=[], unread_events=[])
    if not isinstance(hooks, dict):
        raise CLIError(f"{adapter.hooks_key!r} is not a JSON object")
    removed: list[str] = []
    unread: list[str] = []
    for event in list(hooks):
        entries = hooks[event]
        if not isinstance(entries, list):
            continue
        owned: list[dict[str, Any]] = []
        has_unread = False
        for entry in our_hooks(entries):
            if hook_entry.read(entry, executable) is not None:
                owned.append(entry)
            else:
                has_unread = True
        if has_unread:
            unread.append(event)
        if owned:
            left = _without(entries, owned)
            if left:
                hooks[event] = left
            else:
                del hooks[event]
            removed.append(event)
    remaining_events = {k: v for k, v in hooks.items() if isinstance(v, list) and v}
    if not remaining_events and (not hooks or set(hooks) <= {"enabled"}):
        del document[adapter.hooks_key]
    return UninstallResult(removed_events=removed, unread_events=unread)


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


def settings_bytes(document: dict[str, Any]) -> bytes:
    """Encode a settings document whole before opening any file on disk."""
    try:
        return (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode()
    except UnicodeEncodeError:
        return (json.dumps(document, indent=2) + "\n").encode()


def _sweep_stale_temps(directory: Path) -> None:
    try:
        for entry in directory.iterdir():
            if entry.name.startswith(TEMP_PREFIX) and entry.name.endswith(".tmp"):
                entry.unlink(missing_ok=True)
    except OSError:
        return


def write_settings_atomic(path: Path, document: dict[str, Any]) -> Path:
    """Atomically write ``document`` to ``path``, preserving symlinks.

    Writes to a sibling temporary file, fsyncs it, then replaces the target via
    ``os.replace`` so an interruption mid-write never corrupts the existing
    configuration. Cleans up stale temp files on success or failure.
    """
    if is_forbidden_instruction_file(path):
        raise CLIError(
            f"refusing to write hooks into instruction file {path}; "
            "pass a host settings/hooks JSON file instead"
        )
    target = path.resolve(strict=False) if path.is_symlink() else path
    data = settings_bytes(document)
    target.parent.mkdir(parents=True, exist_ok=True)
    _sweep_stale_temps(target.parent)
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o600
    fd, tmp_name = tempfile.mkstemp(prefix=TEMP_PREFIX, suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


@dataclass(frozen=True)
class HostKitAudit:
    """Read-only audit of one host's installed kit hook entries."""

    installed_count: int
    authorless_entries: tuple[str, ...]
    clone_paths: tuple[tuple[str, str], ...]
    disabled_or_unreviewed: str | None
    stale_events: tuple[str, ...]
    lacking_capabilities: tuple[str, ...]


def find_global_instruction_leaks(
    home: Path | None = None,
) -> tuple[list[tuple[Path, str]], list[tuple[Path, str]]]:
    """Scan global user instruction files read-only for product text markers.

    Returns ``(leaks, unread_errors)`` where ``leaks`` holds ``(path, marker)``
    pairs and ``unread_errors`` holds ``(path, error_name)`` pairs for any
    existing file that could not be inspected.
    """
    leaks: list[tuple[Path, str]] = []
    unread: list[tuple[Path, str]] = []
    for template in GLOBAL_INSTRUCTION_PATHS:
        path = (
            home / template[2:]
            if home is not None and template.startswith("~/")
            else Path(template).expanduser()
        )
        if not path.exists() and not path.is_symlink():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            unread.append((path, type(exc).__name__))
            continue
        lowered = text.lower()
        for marker in PRODUCT_TEXT_MARKERS:
            if marker.lower() in lowered:
                leaks.append((path, marker))
                break
    return leaks, unread


def _entry_author_missing(entry: Mapping[str, Any], adapter: AgentHostAdapter) -> bool:
    """True when a kit-like entry lacks an explicit owner/author marker."""
    if "author" in entry and not str(entry.get("author") or "").strip():
        return True
    owner_key = OWNER_KEYS.get(adapter.host_id)
    if owner_key and "author" not in entry:
        if entry.get("owner") == "" or entry.get("managed_by") == "":
            return True
    return False


def inspect_host_kit_entries(
    adapter: AgentHostAdapter, document: Mapping[str, Any], command: str
) -> HostKitAudit:
    """Audit ``document`` strictly read-only against this module's expected state."""
    import copy

    hooks = read_hooks(dict(document), adapter, command)
    installed_count = 0
    authorless: list[str] = []
    clone_paths: list[tuple[str, str]] = []
    raw_hooks = document.get(adapter.hooks_key)
    if isinstance(raw_hooks, Mapping):
        for event_name, entries in raw_hooks.items():
            if not isinstance(entries, list):
                continue
            for raw_entry in our_hooks(entries):
                if _entry_author_missing(raw_entry, adapter):
                    authorless.append(str(event_name))
                else:
                    parsed = hook_entry.read(raw_entry, command)
                    if parsed is None:
                        authorless.append(str(event_name))
    for event_name, parsed_entries in hooks.items():
        for parsed in parsed_entries:
            if parsed is None:
                if event_name not in authorless:
                    authorless.append(str(event_name))
                continue
            installed_count += 1
            clone = development_clone_root(parsed.executable)
            if clone is not None:
                clone_paths.append((parsed.executable, str(clone)))
    disabled = is_disabled_or_unreviewed(adapter, dict(document))
    stale = (
        tuple(reconcile_hooks(copy.deepcopy(dict(document)), adapter, command))
        if installed_count > 0
        else ()
    )
    lacking = (
        tuple(adapter.delivery.lacking()) if isinstance(adapter, DeliveringHost) else ("delivery",)
    )
    return HostKitAudit(
        installed_count=installed_count,
        authorless_entries=tuple(sorted(set(authorless))),
        clone_paths=tuple(sorted(set(clone_paths))),
        disabled_or_unreviewed=disabled,
        stale_events=stale,
        lacking_capabilities=lacking,
    )
