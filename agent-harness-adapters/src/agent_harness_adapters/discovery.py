"""Which adapters there are and which of their hosts are on this machine.

An adapter is discovered by presence, as a module of
:mod:`agent_harness_adapters.hosts` or through the ``mycelium_cli.agent_hosts``
entry-point group. Every adapter declares its capabilities as structured data
rather than prose, and a broken adapter fails on its own without stopping
discovery of the others.

A hook asks for one built-in host at every tool call (:func:`get_host`), and
for that this module loads nothing but the host's own. What the whole discovery
needs, the metadata of the installed packages above all (70 ms of processor to
import), is imported where it is used.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple

from agent_harness_adapters.adapter import AgentHostAdapter, HostRegistryError, on_path
from agent_harness_adapters.vocabulary import HostCapabilities, LiveSession

if TYPE_CHECKING:
    from pathlib import Path

#: Entry-point group for externally packaged host adapters.
ENTRY_POINTS_GROUP = "mycelium_cli.agent_hosts"


class AdapterLoadError(NamedTuple):
    """An adapter that failed to import or satisfy :class:`AgentHostAdapter`."""

    source: str
    error: str


#: What a faulty adapter can raise, at import or when asked something.
#: ``SystemExit`` is one of them: it is no ``Exception``, and an adapter that
#: called ``sys.exit(2)`` made the hook exit 2, which blocks the session it
#: observes. ``KeyboardInterrupt`` is the person's and passes.
ADAPTER_FAULTS: tuple[type[BaseException], ...] = (Exception, SystemExit)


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


class DiscoveryResult:
    """Loaded host adapters, the subset present on PATH, and any isolated load errors."""

    __slots__ = ("adapters", "errors", "present")

    def __init__(
        self,
        adapters: dict[str, AgentHostAdapter] | None = None,
        present: dict[str, AgentHostAdapter] | None = None,
        errors: list[AdapterLoadError] | None = None,
    ) -> None:
        self.adapters = {} if adapters is None else adapters
        self.present = {} if present is None else present
        self.errors = [] if errors is None else errors


def _hosts_package_dir() -> Path:
    # Deferred import: a hook names its host and lists no directory.
    from pathlib import Path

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
    # Deferred import: only a directory of the caller's is read by path.
    import importlib.util

    mod_name = f"agent_harness_adapters._discovered_host_{path.stem}"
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
    if package:
        return _load_builtin(path.stem)
    return _extract_adapter(_load_module_from_path(path), str(path))


def _load_builtin(name: str) -> AgentHostAdapter:
    source = f"agent_harness_adapters.hosts.{name}"
    return _extract_adapter(importlib.import_module(source), source)


def _adapter_modules(scan_dir: Path) -> list[Path]:
    return [p for p in sorted(scan_dir.glob("*.py")) if not p.stem.startswith("_")]


def discover_hosts(
    *,
    hosts_dir: Path | None = None,
    entry_points_group: str | None = ENTRY_POINTS_GROUP,
    which: Callable[[str], str | None] = on_path,
) -> DiscoveryResult:
    """Discover host adapters by presence on disk and via entry points.

    Never reads a central hardcoded list of hosts. Every module is imported
    and validated inside its own fault boundary so a broken adapter records
    its error and never stops the healthy ones from loading.
    """
    # Deferred import: it is the dearest of all, and a hook does not get here.
    import importlib.metadata

    result = DiscoveryResult()
    default_dir = _hosts_package_dir()
    scan_dir = default_dir if hosts_dir is None else hosts_dir
    use_package_import = scan_dir.resolve() == default_dir.resolve()

    if scan_dir.is_dir():
        for path in _adapter_modules(scan_dir):
            source = (
                f"agent_harness_adapters.hosts.{path.stem}" if use_package_import else str(path)
            )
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


def _named(host_id: str, hosts_dir: Path | None) -> AgentHostAdapter | None:
    """The adapter of the module named after the host; None when there is no
    such module or it is broken: the whole discovery records the fault."""
    try:
        if hosts_dir is None:
            # A name with a dot in it would import a module of a module.
            plain = host_id.isidentifier() and not host_id.startswith("_")
            return _load_builtin(host_id) if plain else None
        for path in _adapter_modules(hosts_dir):
            if path.stem == host_id:
                return _load_adapter(path, package=False)
    except ADAPTER_FAULTS:
        return None
    return None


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
    named = _named(host_id, hosts_dir)
    if named is not None and named.host_id == host_id:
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
