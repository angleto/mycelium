"""Host contract, presence-based adapter discovery, and local session state
(docs/adr/0078, amendment of 2026-12-17).

Standard library only, on purpose. The hook entry point imports this module
on every tool call of every session (``session_hook``), and the CLI with its
HTTP client takes 0.7 to 0.9 s to start where a bare interpreter takes 0.1 s
(measured 2026-11-26); a hook that cost a second of CPU per tool call across
ten sessions would be a tax nobody agreed to.

Each coding-agent harness (Claude Code, Codex, Gemini CLI, Antigravity ``agy``)
is an adapter discovered by presence under ``mycelium_cli.hosts`` or through
the ``mycelium_cli.agent_hosts`` entry-point group. Every adapter declares its
capabilities as structured data rather than prose, and a broken adapter fails
on its own without stopping discovery of the others.
"""

from __future__ import annotations

import contextlib
import enum
import importlib
import importlib.metadata
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from mycelium_cli.config import state_dir


class HostId(enum.StrEnum):
    """Closed set of built-in agent host identifiers."""

    CLAUDE_CODE = "claude_code"
    CODEX = "codex"
    GEMINI_CLI = "gemini_cli"
    AGY = "agy"


class HostCapability(enum.StrEnum):
    """Capabilities an agent host adapter declares as structured data."""

    LIVE_REGISTRY = "live_registry"
    LIFECYCLE_EVENTS = "lifecycle_events"
    CONTEXT_INJECTION = "context_injection"
    WAKE = "wake"
    USAGE_EXPORT = "usage_export"
    HUB_SESSION_ID = "hub_session_id"
    RESUME = "resume"
    PERMISSION_PROMPTS = "permission_prompts"
    MESSAGES_IN_TURN = "messages_in_turn"


class HookEventKind(enum.StrEnum):
    """Normalized lifecycle actions emitted by a host adapter's hook parser."""

    START = "start"
    ATTENTION = "attention"
    PERSON_IDLE = "person_idle"
    CLOSE = "close"
    NOOP = "noop"


class StartSource(enum.StrEnum):
    """Why a host started a session now, as the server's ``SessionStart``
    names it. A host's own value outside this set is not sent: the server
    refuses an opening that names one it does not know, and an opening that
    names none begins as any new conversation does."""

    STARTUP = "startup"
    RESUME = "resume"
    CLEAR = "clear"
    COMPACT = "compact"


LiveStatus = Literal["busy", "waiting", "idle"]
LIVE_STATUSES: frozenset[str] = frozenset({"busy", "waiting", "idle"})

#: ``claude agents --json`` measured at 0.5 to 0.7 s; ten is a bound for a
#: loaded machine, not an expectation.
REGISTRY_TIMEOUT_S = 10.0

#: Entry-point group for externally packaged host adapters.
ENTRY_POINTS_GROUP = "mycelium_cli.agent_hosts"


class HostRegistryError(Exception):
    """The host's live registry could not be read, or answered a shape this
    adapter does not know. Carries the command so the message says what to
    run to see for oneself."""

    def __init__(self, message: str, command: str) -> None:
        super().__init__(f"{message} (from `{command}`)")
        self.command = command


class HookStateError(Exception):
    """What this machine last sent for a session is on file and cannot be
    read, or is not a session's state. It is not an answer: the session was
    opened here, and only what was said of it is unknown. So it is never the
    None of a session no hook opened, which accepts no messages and belongs
    to no experiment. The message names the file and quotes nothing of it."""


class UnknownHostError(ValueError):
    """Raised when a caller names a host identifier that no adapter provides."""

    def __init__(
        self, host: str, known: tuple[str, ...], errors: tuple[AdapterLoadError, ...] = ()
    ) -> None:
        listing = ", ".join(sorted(known)) or "none"
        broken = "".join(f"; {e.source} failed to load: {e.error}" for e in errors)
        super().__init__(f"unknown agent host {host!r} (known: {listing}){broken}")
        self.host = host
        self.known = known


@dataclass(frozen=True, slots=True)
class HostCapabilities:
    """What a host supports, declared as data rather than prose.

    The last three are said by the driver of a session the orchestrator runs
    (docs/adr/0121, amendment of 2026-12-22). They have a default because an
    adapter that only observes a session a person started has none to say."""

    live_registry: bool
    lifecycle_events: bool
    context_injection: bool
    wake: bool
    usage_export: bool
    hub_session_id: bool
    resume: bool = False
    permission_prompts: bool = False
    messages_in_turn: bool = False

    def as_dict(self) -> dict[str, bool]:
        return {
            HostCapability.LIVE_REGISTRY.value: self.live_registry,
            HostCapability.LIFECYCLE_EVENTS.value: self.lifecycle_events,
            HostCapability.CONTEXT_INJECTION.value: self.context_injection,
            HostCapability.WAKE.value: self.wake,
            HostCapability.USAGE_EXPORT.value: self.usage_export,
            HostCapability.HUB_SESSION_ID.value: self.hub_session_id,
            HostCapability.RESUME.value: self.resume,
            HostCapability.PERMISSION_PROMPTS.value: self.permission_prompts,
            HostCapability.MESSAGES_IN_TURN.value: self.messages_in_turn,
        }

    def declared(self) -> list[str]:
        """The capabilities the host has, as an opening sends them. What a
        session lacks is derived by the server, which knows whether a relay
        serves it and who reports it."""
        return [name for name, has in self.as_dict().items() if has]


@dataclass(frozen=True, slots=True)
class LiveSession:
    """One session a host lists as alive on this machine."""

    host_ref: str
    pid: int | None
    cwd: str
    kind: str
    status: LiveStatus | None
    waiting_for: str | None
    name: str | None
    agent: str = HostId.CLAUDE_CODE.value


@dataclass(frozen=True, slots=True)
class HookEvent:
    """Normalized event parsed from one host's hook payload."""

    host: str
    kind: HookEventKind
    host_ref: str
    cwd: str = ""
    attention: str | None = None
    blocked_on: str | None = None
    prompt: str | None = None
    prompt_hash: str | None = None
    reply: str | None = None
    turn_key: str | None = None
    model: str | None = None
    #: The subagent the event comes from. None: the session itself.
    agent_id: str | None = None
    root_host_ref: str | None = None
    transcript_path: str | None = None
    is_turn_end: bool = False
    source: str | None = None
    #: With a wait: when the person last prompted in the session, ISO 8601,
    #: as the host's own record shows it. None: the host does not say, or
    #: its record shows no prompt of the person.
    person_prompt_at: str | None = None
    #: With a start: this adapter sends ``person_prompt_at`` with its waits,
    #: so the server takes a prompt as the person's only through it.
    reports_person_prompts: bool = False
    raw_event: str = ""

    def __post_init__(self) -> None:
        """An empty or blank ``agent_id`` names nobody: the event is the
        session's own. Decided here, so an adapter passes on what its host
        sent. Three adapters each held a copy of the rule, and one from
        another package that held none had every start of its sessions
        dropped as a subagent's, with nothing in the log."""
        object.__setattr__(self, "agent_id", str(self.agent_id or "").strip() or None)


@dataclass(frozen=True, slots=True)
class StartOutput:
    """What a host adapter wants ``SessionStart`` to emit back to the host."""

    stdout_payload: dict[str, Any] | None = None
    env_file_var: str | None = None


@runtime_checkable
class AgentHostAdapter(Protocol):
    """Contract every coding-agent host adapter implements."""

    host_id: str
    display_name: str
    binary_name: str
    capabilities: HostCapabilities
    hook_events: frozenset[str]
    #: The top-level key of the host's hooks file the events sit under.
    hooks_key: str

    def is_present(self, *, which: Callable[[str], str | None] = shutil.which) -> bool:
        """Whether this host's executable is available on PATH."""

    def parse_hook(self, payload: dict[str, Any], *, state: HookState | None = None) -> HookEvent:
        """Map a raw hook stdin JSON object onto a normalized :class:`HookEvent`."""

    def format_start_output(self, context: str) -> StartOutput:
        """Format the ``SessionStart`` context injection payload for this host."""

    def live_sessions(self) -> list[LiveSession]:
        """Return every session this host reports as alive on this machine.

        Hosts without ``live_registry`` return an empty list. Hosts with
        ``live_registry`` raise :class:`HostRegistryError` on command or
        schema failure rather than returning an empty list silently."""

    def hooks_config(self, command: str, *, relay: bool = False) -> dict[str, Any]:
        """The hook entries for this host by event, as they go under
        :attr:`hooks_key` in its hooks file, timeouts in the host's unit."""


@dataclass(frozen=True, slots=True)
class AdapterLoadError:
    """An adapter that failed to import or satisfy :class:`AgentHostAdapter`."""

    source: str
    error: str


#: What a faulty adapter can raise, at import or when asked something.
#: ``SystemExit`` is one of them: it is no ``Exception``, and an adapter that
#: called ``sys.exit(2)`` made the hook exit 2, which blocks the session it
#: observes. ``KeyboardInterrupt`` is the person's and passes.
ADAPTER_FAULTS: tuple[type[BaseException], ...] = (Exception, SystemExit)


@dataclass(slots=True)
class DiscoveryResult:
    """Loaded host adapters, the subset present on PATH, and any isolated load errors."""

    adapters: dict[str, AgentHostAdapter] = field(default_factory=dict)
    present: dict[str, AgentHostAdapter] = field(default_factory=dict)
    errors: list[AdapterLoadError] = field(default_factory=list)


def _hosts_package_dir() -> Path:
    return Path(__file__).resolve().parent / "hosts"


def _extract_adapter(obj: Any, source: str) -> AgentHostAdapter:
    candidate = obj
    if hasattr(obj, "create_adapter") and callable(obj.create_adapter):
        candidate = obj.create_adapter()
    elif hasattr(obj, "ADAPTER"):
        candidate = obj.ADAPTER
    elif callable(obj) and not isinstance(obj, AgentHostAdapter):
        candidate = obj()
    if not isinstance(candidate, AgentHostAdapter):
        raise TypeError(f"{source} does not provide an AgentHostAdapter")
    if not isinstance(candidate.host_id, str) or not candidate.host_id.strip():
        raise ValueError(f"{source} declares an empty host_id")
    if not isinstance(candidate.capabilities, HostCapabilities):
        raise TypeError(f"{source} capabilities must be a HostCapabilities instance")
    return candidate


def _load_module_from_path(path: Path) -> Any:
    mod_name = f"mycelium_cli._discovered_host_{path.stem}"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"could not build import spec for {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(mod_name, None)
        raise
    return module


def _load_adapter(path: Path, *, package: bool) -> AgentHostAdapter:
    """The adapter of one module of a hosts directory; raises what it raises."""
    source = f"mycelium_cli.hosts.{path.stem}" if package else str(path)
    module = importlib.import_module(source) if package else _load_module_from_path(path)
    return _extract_adapter(module, source)


def _adapter_modules(scan_dir: Path) -> list[Path]:
    return [p for p in sorted(scan_dir.glob("*.py")) if not p.stem.startswith("_")]


def discover_hosts(
    *,
    hosts_dir: Path | None = None,
    entry_points_group: str | None = ENTRY_POINTS_GROUP,
    which: Callable[[str], str | None] = shutil.which,
) -> DiscoveryResult:
    """Discover host adapters by presence on disk and via entry points.

    Never reads a central hardcoded list of hosts. Every module is imported
    and validated inside its own fault boundary so a broken adapter records
    its error and never stops the healthy ones from loading.
    """
    result = DiscoveryResult()
    default_dir = _hosts_package_dir()
    scan_dir = default_dir if hosts_dir is None else hosts_dir
    use_package_import = scan_dir.resolve() == default_dir.resolve()

    if scan_dir.is_dir():
        for path in _adapter_modules(scan_dir):
            source = f"mycelium_cli.hosts.{path.stem}" if use_package_import else str(path)
            try:
                adapter = _load_adapter(path, package=use_package_import)
            except ADAPTER_FAULTS as exc:  # isolate broken adapters so discovery continues
                result.errors.append(
                    AdapterLoadError(source=source, error=f"{type(exc).__name__}: {exc}")
                )
                continue
            result.adapters[adapter.host_id] = adapter

    if entry_points_group:
        eps: tuple[importlib.metadata.EntryPoint, ...]
        try:
            eps = tuple(importlib.metadata.entry_points(group=entry_points_group))
        except Exception as exc:  # isolate broken entry-point metadata
            result.errors.append(
                AdapterLoadError(source=entry_points_group, error=f"{type(exc).__name__}: {exc}")
            )
            eps = ()
        for ep in eps:
            source = f"entry_point:{ep.name}"
            try:
                loaded = ep.load()
                adapter = _extract_adapter(loaded, source)
            except ADAPTER_FAULTS as exc:  # isolate broken entry points so discovery continues
                result.errors.append(
                    AdapterLoadError(source=source, error=f"{type(exc).__name__}: {exc}")
                )
                continue
            result.adapters[adapter.host_id] = adapter

    for host_id, adapter in result.adapters.items():
        try:
            if adapter.is_present(which=which):
                result.present[host_id] = adapter
        except ADAPTER_FAULTS as exc:  # isolate broken presence probes
            result.errors.append(
                AdapterLoadError(
                    source=f"{host_id}.is_present", error=f"{type(exc).__name__}: {exc}"
                )
            )
    return result


def get_host(
    host_id: str,
    *,
    hosts_dir: Path | None = None,
    entry_points_group: str | None = ENTRY_POINTS_GROUP,
) -> AgentHostAdapter:
    """Return the adapter for ``host_id``, or fail explicitly.

    The module named after the host is loaded alone. The hook asks for one
    host at every tool call, and importing them all made each session pay for
    the others: an adapter slow to import delayed every host by as much. The
    whole discovery runs only for a host no module is named after, and to say
    in the error which adapters are known and which failed to load."""
    scan_dir = _hosts_package_dir() if hosts_dir is None else hosts_dir
    for path in _adapter_modules(scan_dir):
        if path.stem != host_id:
            continue
        try:
            named = _load_adapter(path, package=hosts_dir is None)
        except ADAPTER_FAULTS:
            break  # the discovery below records the fault for the error
        if named.host_id == host_id:
            return named
    found = discover_hosts(hosts_dir=hosts_dir, entry_points_group=entry_points_group)
    adapter = found.adapters.get(host_id)
    if adapter is None:
        raise UnknownHostError(host_id, tuple(sorted(found.adapters)), tuple(found.errors))
    return adapter


def live_sessions(
    host_id: str | None = None,
    *,
    discovery: DiscoveryResult | None = None,
) -> list[LiveSession]:
    """Live sessions reported by one named host or by every present host with
    a live registry.

    When ``host_id`` is omitted, queries every present adapter whose
    ``capabilities.live_registry`` is True (for backwards compatibility with
    the Claude Code launcher, if no adapter is detected on PATH and Claude Code
    is requested explicitly via ``host_id``, its error surfaces unchanged)."""
    found = discovery if discovery is not None else discover_hosts()
    if host_id is not None:
        adapter = found.adapters.get(host_id)
        if adapter is None:
            raise UnknownHostError(host_id, tuple(sorted(found.adapters)))
        if not adapter.capabilities.live_registry:
            return []
        return adapter.live_sessions()
    sessions: list[LiveSession] = []
    for adapter in found.present.values():
        if adapter.capabilities.live_registry:
            sessions.extend(adapter.live_sessions())
    return sessions


def collect_live_sessions(
    *,
    discovery: DiscoveryResult | None = None,
) -> tuple[list[LiveSession], list[str]]:
    """Query every present host with ``live_registry``, isolating failures per
    host so one broken registry never blinds the others."""
    found = discovery if discovery is not None else discover_hosts()
    sessions: list[LiveSession] = []
    notes: list[str] = [
        f"host adapter {err.source} failed to load: {err.error}" for err in found.errors
    ]
    for adapter in found.present.values():
        if not adapter.capabilities.live_registry:
            continue
        try:
            sessions.extend(adapter.live_sessions())
        except HostRegistryError as exc:
            notes.append(f"{adapter.display_name} sessions could not be read: {exc}")
    return sessions, notes


@dataclass(frozen=True, slots=True)
class Pane:
    """Where a session is in tmux: what ``switch-client`` and a person need."""

    pane_id: str
    session: str
    window_index: str
    window_name: str

    @property
    def target(self) -> str:
        return f"{self.session}:{self.window_index}"


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


def machine_label() -> str:
    """``MYCELIUM_MACHINE_LABEL``, else the short hostname. Short because the
    domain part is the same on every machine a person has and is noise on a
    row."""
    label = (os.environ.get("MYCELIUM_MACHINE_LABEL") or "").strip()
    return label or socket.gethostname().split(".")[0]


def _git(cwd: str, *args: str) -> str | None:
    try:
        r = subprocess.run(  # noqa: S603  # argv list, no shell; the directory is the value of -C, never a command or an option
            ["git", "-C", cwd, *args],  # noqa: S607  # found on PATH on purpose: host binaries, git, ps and tmux live where the person installed them
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def project_name(cwd: str) -> str:
    """What the session works on, as a person names it: the repository.

    A linked worktree is named after its repository and the worktree, so two
    sessions on two worktrees of one project read apart (``mycelium ·
    sessions``); a directory outside git is its own name. Never a path: the
    server's copy is read by every member of the workspace."""
    top = _git(cwd, "rev-parse", "--show-toplevel")
    if top is None:
        return Path(cwd).name or cwd
    common = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    repo = Path(common).parent.name if common else Path(top).name
    here = Path(top).name
    return repo if here == repo else f"{repo} · {here}"


def attention_of(live: LiveSession) -> tuple[str, str | None]:
    """The server's attention for what a live registry entry says right now.

    ``waiting`` on a permission prompt or a sandbox or worker request is
    blocked on a permission; any other wait (``input needed``, a dialog) is
    blocked on a question. ``idle`` is the person's turn."""
    if live.status == "waiting":
        w = (live.waiting_for or "").lower()
        if "permission" in w or "request" in w:
            return "blocked", "permission"
        return "blocked", "question"
    if live.status == "idle":
        return "your_turn", None
    return "working", None


# ---------------------------------------------------------------------------
# tmux
# ---------------------------------------------------------------------------


def _parents() -> dict[int, int]:
    """pid -> parent pid for every process, from ``ps``, which answers the
    same columns on Linux and macOS (``/proc`` exists on one of them)."""
    try:
        r = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid="],  # noqa: S607  # found on PATH on purpose: host binaries, git, ps and tmux live where the person installed them
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out: dict[int, int] = {}
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            out[int(parts[0])] = int(parts[1])
    return out


def tmux_panes() -> dict[int, Pane]:
    """Every tmux pane by the pid of the process it runs. Empty when tmux is
    not running: a session outside tmux is still listed, without a place to
    jump to."""
    fmt = "#{pane_pid}\t#{pane_id}\t#{session_name}\t#{window_index}\t#{window_name}"
    try:
        r = subprocess.run(  # noqa: S603  # argv is a literal list, no shell, no input from outside
            ["tmux", "list-panes", "-a", "-F", fmt],  # noqa: S607  # found on PATH on purpose: host binaries, git, ps and tmux live where the person installed them
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if r.returncode != 0:
        return {}
    panes: dict[int, Pane] = {}
    for line in r.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 5 and parts[0].isdigit():
            panes[int(parts[0])] = Pane(
                pane_id=parts[1], session=parts[2], window_index=parts[3], window_name=parts[4]
            )
    return panes


def panes_of(sessions: list[LiveSession]) -> dict[str, Pane]:
    """host_ref -> the pane its process runs in, by walking each pid up to a
    pane's pid. Measured on 2026-11-26: 10 interactive sessions out of 10."""
    panes = tmux_panes()
    if not panes:
        return {}
    parents = _parents()
    out: dict[str, Pane] = {}
    for s in sessions:
        pid, seen = s.pid, 0
        while pid and pid > 1 and seen < 64:
            if pid in panes:
                out[s.host_ref] = panes[pid]
                break
            pid = parents.get(pid, 0)
            seen += 1
    return out


def switch_to(pane: Pane) -> None:
    """Bring the person to the pane: its session, its window, the pane."""
    subprocess.run(  # noqa: S603  # argv is a literal list, no shell, no input from outside
        [  # noqa: S607  # found on PATH on purpose: host binaries, git, ps and tmux live where the person installed them
            "tmux",
            "switch-client",
            "-t",
            pane.session,
            ";",
            "select-window",
            "-t",
            pane.target,
            ";",
            "select-pane",
            "-t",
            pane.pane_id,
        ],
        check=False,
    )


# ---------------------------------------------------------------------------
# What the hooks remember
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class HookState:
    """What the hooks of one host session wrote down: the Mycelium session it
    opened, the last attention they sent, the profile they sent it on, the
    host identifier, the join key the agent was given, and whether its session
    was opened as accepting messages, so that every reopening says the same.

    ``sent`` is what makes a ``PostToolUse`` cost a file read and nothing
    else when the session was already reported as working. ``join_key`` is
    presented again whenever the session is reopened, so the server keeps it
    and the key in the agent's context stays valid. The directory is the
    user's own (mode 0700); the key grants membership of a worker in this
    session's row and nothing else."""

    host_ref: str
    session_id: str
    sent: str
    profile: str | None = None
    join_key: str | None = None
    accepts_messages: bool = False
    #: Whether the session was opened saying its waits carry when the person
    #: last prompted, so that a reopening from a later hook says the same.
    reports_person_prompts: bool = False
    #: The session's directory, as its hooks last opened it: where the
    #: boundary hook reads ``HEAD``'s reflog when a ``Stop`` names none
    #: (docs/adr/0119). A local fact; it never reaches the server.
    cwd: str | None = None
    #: The arm of the restart experiment the server assigned (``A``, ``B``),
    #: or None outside it. Read by the boundary hook, which does nothing
    #: outside arm B, and written into every record of the reset shadow.
    arm: str | None = None
    #: Which host adapter owns this session state.
    agent: str = HostId.CLAUDE_CODE.value
    #: Last model reported by this session's hooks, when the host provides one.
    model: str | None = None
    #: Short digest of the last user prompt sent for hosts whose pre-invocation
    #: hook re-fires with the same prompt when a subagent returns (``agy``).
    last_prompt_hash: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "host_ref": self.host_ref,
            "session_id": self.session_id,
            "sent": self.sent,
            "profile": self.profile,
            "join_key": self.join_key,
            "accepts_messages": self.accepts_messages,
            "reports_person_prompts": self.reports_person_prompts,
            "cwd": self.cwd,
            "arm": self.arm,
            "agent": self.agent,
            "model": self.model,
            "last_prompt_hash": self.last_prompt_hash,
        }


def sessions_dir() -> Path:
    return state_dir() / "sessions"


def _state_path(host_ref: str) -> Path:
    # The host's id is a uuid today; anything else is reduced to a safe name
    # rather than trusted as a path component.
    safe = "".join(c for c in host_ref if c.isalnum() or c in "-_")[:128] or "unnamed"
    return sessions_dir() / f"{safe}.json"


def load_state(host_ref: str) -> HookState | None:
    """What this machine last sent for the session; None when it never
    opened it, :class:`HookStateError` when the file does not say."""
    path = _state_path(host_ref)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise HookStateError(f"{path} could not be read ({exc.strerror})") from exc
    except ValueError as exc:  # not UTF-8, or not JSON
        raise HookStateError(f"{path} does not hold a session's state") from exc
    if not isinstance(data, dict) or not {"host_ref", "session_id"} <= data.keys():
        raise HookStateError(f"{path} does not hold a session's state")
    return HookState(
        host_ref=str(data["host_ref"]),
        session_id=str(data["session_id"]),
        sent=str(data.get("sent") or ""),
        profile=data.get("profile"),
        join_key=data.get("join_key"),
        accepts_messages=bool(data.get("accepts_messages")),
        reports_person_prompts=bool(data.get("reports_person_prompts")),
        cwd=data.get("cwd"),
        arm=data.get("arm") if data.get("arm") in ("A", "B") else None,
        agent=str(data.get("agent") or HostId.CLAUDE_CODE.value),
        model=data.get("model"),
        last_prompt_hash=data.get("last_prompt_hash"),
    )


def save_state(state: HookState) -> None:
    """Atomically: two hooks of one session can run at once (async hooks are
    not serialised), and a half-written file would lose the session id."""
    d = sessions_dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state.to_json(), f)
        os.replace(tmp, _state_path(state.host_ref))
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def drop_state(host_ref: str) -> None:
    _state_path(host_ref).unlink(missing_ok=True)


def state_refs() -> list[str]:
    """The sessions this machine has a state file for."""
    d = sessions_dir()
    try:
        files = os.listdir(d)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise HookStateError(f"{d} could not be read ({exc.strerror})") from exc
    # One that begins with a dot is being written (:func:`save_state`).
    return [f.removesuffix(".json") for f in files if f.endswith(".json") and f[0] != "."]


def all_states() -> dict[str, HookState]:
    """Every state this machine can read. One it cannot is left out here:
    :func:`load_state` tells it to whoever asks for that session."""
    out: dict[str, HookState] = {}
    for ref in state_refs():
        with contextlib.suppress(HookStateError):
            if (st := load_state(ref)) is not None:
                out[st.host_ref] = st
    return out


def log_path() -> Path:
    return state_dir() / "hooks.log"
