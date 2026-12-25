"""What an adapter provides for its host, and what it can raise."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from agent_harness_adapters.vocabulary import (
    HookEvent,
    HostCapabilities,
    LiveSession,
    StartOutput,
)


class HostRegistryError(Exception):
    """The host's live registry could not be read, or answered a shape this
    adapter does not know. Carries the command so the message says what to
    run to see for oneself."""

    def __init__(self, message: str, command: str) -> None:
        super().__init__(f"{message} (from `{command}`)")
        self.command = command


class LastSent(Protocol):
    """What the caller last sent of a session, for the one adapter that cannot
    read an event without it (``agy``, which tells a turn's first prompt
    twice). Where it is kept is the caller's."""

    @property
    def sent(self) -> str:
        """The last attention sent and what blocked it, joined by a colon:
        ``your_turn:``, ``blocked:permission``. Empty when none was."""

    @property
    def last_prompt_hash(self) -> str | None:
        """The ``prompt_hash`` of the last event that carried one."""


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

    def parse_hook(self, payload: dict[str, Any], *, state: LastSent | None = None) -> HookEvent:
        """Map a raw hook stdin JSON object onto a normalized :class:`HookEvent`."""

    def format_start_output(self, context: str) -> StartOutput:
        """Format the ``SessionStart`` context injection payload for this host."""

    def live_sessions(self) -> list[LiveSession]:
        """Return every session this host reports as alive on this machine.

        Hosts without ``live_registry`` return an empty list. Hosts with
        ``live_registry`` raise :class:`HostRegistryError` on command or
        schema failure rather than returning an empty list silently."""

    def hooks_config(
        self, command: str, *, relay: str | None = None, boundary: str | None = None
    ) -> dict[str, Any]:
        """The hook entries for this host by event, as they go under
        :attr:`hooks_key` in its hooks file, timeouts in the host's unit.

        ``command`` reports an event. The others are the options that ask it
        for something more, in the caller's own spelling, and None leaves it
        out: ``relay``, at a start, to start the relay too (docs/adr/0079);
        ``boundary``, an entry of its own at the end of a turn, for the
        boundary rule (docs/adr/0119). A host with no place for one ignores
        it."""
