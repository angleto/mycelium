"""The closed types an adapter, the CLI and the server say things in
(docs/adr/0078, docs/adr/0121, docs/adr/0134). Imports nothing else of the
package: the server needs these and no adapter.

Named tuples and not dataclasses, whose module costs 24 ms of processor to
import: a hook loads this at every tool call of every session."""

from __future__ import annotations

import enum
from typing import Any, Literal, NamedTuple


class HostId(enum.StrEnum):
    """Closed set of built-in agent host identifiers."""

    CLAUDE_CODE = "claude_code"
    CODEX = "codex"
    GEMINI_CLI = "gemini_cli"
    AGY = "agy"


class HostCapability(enum.StrEnum):
    """What a session's service can do, as whoever opens the session declares
    it (docs/adr/0078, amendment of 2026-12-17). Closed, unlike the services:
    the page has words for each and the server acts on some."""

    LIVE_REGISTRY = "live_registry"
    LIFECYCLE_EVENTS = "lifecycle_events"
    CONTEXT_INJECTION = "context_injection"
    WAKE = "wake"
    USAGE_EXPORT = "usage_export"
    HUB_SESSION_ID = "hub_session_id"
    #: The three of a driver (docs/adr/0121, amendment of 2026-12-22): the
    #: session can be taken up again by its id, asks its person through the
    #: orchestrator before acting, and takes a message during a turn.
    RESUME = "resume"
    PERMISSION_PROMPTS = "permission_prompts"
    MESSAGES_IN_TURN = "messages_in_turn"


class DeliveryCapability(enum.StrEnum):
    """What can be handed to a session, and known of it, where the host's
    hooks run (docs/adr/0134, decision 3). A type of its own and not more
    members of :class:`HostCapability`: it is the deliverer that knows these
    and not whoever reports the session, and a server refuses an opening
    that names a host capability it does not know.

    A text at a session's start is not here: ``context_injection`` has said
    that since docs/adr/0078. Which output each of the first three stands
    for is ``delivery.CAPABILITY_OF``."""

    #: A text the model reads before its next step.
    STEP_CONTEXT = "step_context"
    #: A call refused before it runs, with a text the model reads.
    CALL_REFUSAL = "call_refusal"
    #: A turn's end refused, with a text the model goes on from.
    END_REFUSAL = "end_refusal"
    #: The events of a subagent, told from the session's own.
    SUBAGENT_EVENTS = "subagent_events"
    #: Every text handed over can be looked for in the reader's record.
    DELIVERY_RECEIPT = "delivery_receipt"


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


class HostCapabilities(NamedTuple):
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


class LiveSession(NamedTuple):
    """One session a host lists as alive on this machine."""

    host_ref: str
    pid: int | None
    cwd: str
    kind: str
    status: LiveStatus | None
    waiting_for: str | None
    name: str | None
    agent: str = HostId.CLAUDE_CODE.value


class _HookEvent(NamedTuple):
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


class HookEvent(_HookEvent):
    """Normalized event parsed from one host's hook payload."""

    __slots__ = ()

    def __new__(
        cls,
        host: str,
        kind: HookEventKind,
        host_ref: str,
        cwd: str = "",
        attention: str | None = None,
        blocked_on: str | None = None,
        prompt: str | None = None,
        prompt_hash: str | None = None,
        reply: str | None = None,
        turn_key: str | None = None,
        model: str | None = None,
        agent_id: str | None = None,
        root_host_ref: str | None = None,
        transcript_path: str | None = None,
        is_turn_end: bool = False,
        source: str | None = None,
        person_prompt_at: str | None = None,
        reports_person_prompts: bool = False,
        raw_event: str = "",
    ) -> HookEvent:
        """An empty or blank ``agent_id`` names nobody: the event is the
        session's own. Decided here, so an adapter passes on what its host
        sent. Three adapters each held a copy of the rule, and one from
        another package that held none had every start of its sessions
        dropped as a subagent's, with nothing in the log."""
        normalized_agent_id = str(agent_id or "").strip() or None
        return super().__new__(
            cls,
            host=host,
            kind=kind,
            host_ref=host_ref,
            cwd=cwd,
            attention=attention,
            blocked_on=blocked_on,
            prompt=prompt,
            prompt_hash=prompt_hash,
            reply=reply,
            turn_key=turn_key,
            model=model,
            agent_id=normalized_agent_id,
            root_host_ref=root_host_ref,
            transcript_path=transcript_path,
            is_turn_end=is_turn_end,
            source=source,
            person_prompt_at=person_prompt_at,
            reports_person_prompts=reports_person_prompts,
            raw_event=raw_event,
        )


class StartOutput(NamedTuple):
    """What a host adapter wants ``SessionStart`` to emit back to the host."""

    stdout_payload: dict[str, Any] | None = None
    env_file_var: str | None = None
