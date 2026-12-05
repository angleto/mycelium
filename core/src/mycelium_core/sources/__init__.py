"""Source adapters: what a pull connector reads, normalised (docs/adr/0096).

A source adapter is the ONLY place that knows a service: its tool names, the
shape of its answers, its quirks. It turns what a remote MCP server returns
into a :class:`Recording`, and the sync (``services.source_sync``) turns a
Recording into a note without knowing which service it came from. Plaud is
the first adapter; another service is another module in this package.

Discovery is by presence: every module in this package that defines a
module-level ``ADAPTER`` is an adapter, registered under ``ADAPTER.name``.
There is no list to edit, and a module that fails to import is reported and
skipped, so one broken adapter never takes the others down.
"""

from __future__ import annotations

import datetime
import importlib
import logging
import pkgutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

_log = logging.getLogger("mycelium.sources")


class SourceError(Exception):
    """The source could not answer this time (an error result, an unreadable
    payload, an expired link). Transient from the sync's point of view: the
    recording is retried on a later run. The message is for the log and for
    ``last_sync_error``; it never carries a URL (presigned URLs are
    credentials)."""


class SourceUnsupported(SourceError):
    """The server speaks a dialect this adapter does not read (a tool set it
    was not written for). Not transient: a later run fails the same way."""


@dataclass(frozen=True, slots=True)
class Segment:
    speaker: str
    start_ms: int
    text: str


@dataclass(frozen=True, slots=True)
class Mark:
    """A point a person marked on the device while recording."""

    at_ms: int


@dataclass(frozen=True, slots=True)
class Topic:
    start_ms: int
    title: str


@dataclass(frozen=True, slots=True)
class AudioFile:
    #: A short-lived URL. Read once, right after the fetch; never stored,
    #: never logged.
    url: str = field(repr=False)
    mime_type: str
    extension: str


@dataclass(frozen=True, slots=True)
class RecordingRef:
    """One entry of a source's listing: enough to decide whether to fetch."""

    source_id: str
    started_at: datetime.datetime
    title: str | None


@dataclass(frozen=True, slots=True)
class Recording:
    """A recording as every adapter returns it. ``None`` for a section means
    the source does not have it yet (the transcript of a recording made
    after the plan's minutes ran out); an empty tuple means it has it and
    it is empty."""

    source_id: str
    title: str | None
    started_at: datetime.datetime
    duration_ms: int
    summary_md: str | None = None
    transcript: tuple[Segment, ...] | None = None
    outline: tuple[Topic, ...] = ()
    marks: tuple[Mark, ...] = ()
    audio: AudioFile | None = None

    @property
    def speakers(self) -> frozenset[str]:
        return frozenset(s.speaker for s in self.transcript or () if s.speaker)

    @property
    def missing(self) -> frozenset[str]:
        """What a later read may still bring."""
        out = set()
        if self.transcript is None:
            out.add("transcript")
        if self.summary_md is None:
            out.add("summary")
        if self.audio is None:
            out.add("audio")
        return frozenset(out)


@runtime_checkable
class ToolSession(Protocol):
    """An initialised session with a remote MCP server, as an adapter sees it."""

    #: Tool name -> its input JSON schema, from ``tools/list``.
    tools: Mapping[str, Mapping[str, Any]]

    async def call(self, name: str, arguments: Mapping[str, Any]) -> Any:
        """The tool's result as JSON (structured content, or the JSON text of
        its first text block). An error result raises :class:`SourceError`."""
        ...

    async def fetch(self, url: str, *, max_bytes: int) -> bytes:
        """GET a URL the server returned (a data link), WITHOUT the server's
        bearer, through the same public-address check. Over ``max_bytes`` or
        a non-200 answer raises :class:`SourceError`."""
        ...


@runtime_checkable
class SourceAdapter(Protocol):
    #: Stored in ``ingest_connectors.adapter``.
    name: str
    #: Shown to a person ("Plaud").
    label: str

    def check(self, session: ToolSession) -> None:
        """Raise :class:`SourceUnsupported` if this server is not one this
        adapter reads."""
        ...

    async def list_since(
        self, session: ToolSession, since: datetime.datetime | None
    ) -> Sequence[RecordingRef]:
        """Recordings that started at or after ``since`` (all when None),
        oldest first."""
        ...

    async def fetch(self, session: ToolSession, source_id: str) -> Recording: ...


_REGISTRY: dict[str, SourceAdapter] | None = None


def adapters() -> Mapping[str, SourceAdapter]:
    """Every adapter in this package, by name. Discovered once per process."""
    global _REGISTRY
    if _REGISTRY is None:
        found: dict[str, SourceAdapter] = {}
        for module in pkgutil.iter_modules(__path__):
            if module.name.startswith("_"):
                continue
            try:
                mod = importlib.import_module(f"{__name__}.{module.name}")
            except Exception:
                _log.exception("source adapter module %s failed to import; skipped", module.name)
                continue
            adapter = getattr(mod, "ADAPTER", None)
            if adapter is None:
                continue
            if not isinstance(adapter, SourceAdapter):
                _log.error("source adapter module %s: ADAPTER is not a SourceAdapter", module.name)
                continue
            if adapter.name in found:
                _log.error("source adapter name %r declared twice; kept the first", adapter.name)
                continue
            found[adapter.name] = adapter
        _REGISTRY = found
    return _REGISTRY


def get_adapter(name: str) -> SourceAdapter | None:
    return adapters().get(name)


__all__ = [
    "AudioFile",
    "Mark",
    "Recording",
    "RecordingRef",
    "Segment",
    "SourceAdapter",
    "SourceError",
    "SourceUnsupported",
    "ToolSession",
    "Topic",
    "adapters",
    "get_adapter",
]
