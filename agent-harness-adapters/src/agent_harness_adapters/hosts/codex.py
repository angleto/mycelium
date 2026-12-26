"""OpenAI Codex CLI host adapter (docs/adr/0078, amendment of 2026-12-17).

The events are the fields of ``HookEventsToml`` (``codex-rs/protocol/src/hooks.rs``,
rev. c618b10) and their payloads the structs of ``codex-rs/hooks/src/schema.rs``.
The names follow Claude Code's, with three differences: a permission wait is
``PermissionRequest``, a turn the person cut short is ``Interrupt``, and there is
no ``Notification``, ``StopFailure`` or ``PostToolUseFailure``. Codex ignores a
key it does not know, so configuring those would only look like observing them:
a question asked in the session and a turn that failed are not told apart here.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from agent_harness_adapters.adapter import LastSent, on_path
from agent_harness_adapters.delivery import (
    Call,
    CountedOn,
    Event,
    EventKind,
    HostDelivery,
    HostEvent,
    HostTool,
    Limit,
    Output,
    OutputKind,
    Over,
    Reader,
    Receipt,
    StartCause,
    TextRule,
    ToolKind,
    Unit,
    told,
    with_asked,
)
from agent_harness_adapters.files import Kept
from agent_harness_adapters.vocabulary import (
    HookEvent,
    HookEventKind,
    HostCapabilities,
    HostId,
    LiveSession,
    StartOutput,
)

if TYPE_CHECKING:
    from agent_harness_adapters.registration import Delivering

_TURN_EVENTS = frozenset({"UserPromptSubmit", "Stop", "Interrupt"})


#: "Codex limits each model-visible hook-output message to roughly 2,500
#: tokens", and an entry may set another limit for its context (hooks
#: reference, read on 26 December 2026; Codex was not run).
_LIMIT = Limit(2_500, Unit.TOKENS, CountedOn.ENTRY, Over.PREVIEW)
#: The payload may name no transcript, and what a transcript looks like is
#: not promised and was not seen.
_CONTEXT = TextRule(limit=_LIMIT, receipt=Receipt.NONE)
#: And the one the entry that opens a session sets for itself, in tokens: over
#: the 2,500 the start text of a session would be cut to a preview
#: (docs/adr/0134, decision 11). That text is held to the 10,000 characters
#: another host takes; this is a token for every two of them.
_START_LIMIT = 5_000
_REFUSAL = TextRule(limit=_LIMIT, receipt=Receipt.ITSELF)

_START = HostEvent((EventKind.STARTED,), frozenset({OutputKind.START_CONTEXT}))
_END = HostEvent((EventKind.ENDING,), frozenset({OutputKind.REFUSE_END}))

DELIVERY = HostDelivery(
    events={
        "SessionStart": _START,
        "SubagentStart": _START,
        "UserPromptSubmit": HostEvent((EventKind.PROMPTED,), frozenset({OutputKind.STEP_CONTEXT})),
        "PreToolUse": HostEvent(
            (EventKind.CALL_ASKED,),
            frozenset({OutputKind.STEP_CONTEXT, OutputKind.REFUSE_CALL}),
        ),
        "PostToolUse": HostEvent((EventKind.CALLS_SETTLED,), frozenset({OutputKind.STEP_CONTEXT})),
        "Stop": _END,
        "SubagentStop": _END,
    },
    outputs={
        OutputKind.START_CONTEXT: _CONTEXT,
        OutputKind.STEP_CONTEXT: _CONTEXT,
        OutputKind.REFUSE_CALL: _REFUSAL,
        OutputKind.REFUSE_END: _REFUSAL,
    },
    # The name of the tool that starts a subagent is not in the reference.
    tools={
        "Bash": HostTool(ToolKind.SHELL, "command"),
        "apply_patch": HostTool(ToolKind.WRITE, "command", patch=True),
    },
    causes=frozenset(StartCause),
    # A subagent is named at its start and at its stop only: its calls carry
    # the parent's session id and nothing that says they are its own.
    subagents=False,
)


_CAUSES = {
    "startup": StartCause.STARTUP,
    "resume": StartCause.RESUME,
    "clear": StartCause.CLEAR,
    "compact": StartCause.COMPACTION,
    "fork": StartCause.FORK,
}


def _text(payload: dict[str, Any], key: str) -> str | None:
    return str(payload.get(key) or "").strip() or None


class CodexHost:
    """Host adapter for OpenAI Codex CLI."""

    host_id: str = HostId.CODEX.value
    display_name: str = "Codex"
    binary_name: str = "codex"
    capabilities: HostCapabilities = HostCapabilities(
        live_registry=False,
        lifecycle_events=True,
        context_injection=True,
        wake=False,
        usage_export=True,
        hub_session_id=False,
    )
    delivery: HostDelivery = DELIVERY
    hook_events: frozenset[str] = frozenset(
        {
            "SessionStart",
            "SessionEnd",
            "UserPromptSubmit",
            "PostToolUse",
            "PermissionRequest",
            "Stop",
            "Interrupt",
        }
    )
    hooks_key: str = "hooks"

    def is_present(self, *, which: Callable[[str], str | None] = on_path) -> bool:
        return which(self.binary_name) is not None

    def parse_hook(self, payload: dict[str, Any], *, state: LastSent | None = None) -> HookEvent:
        del state
        event = str(payload.get("hook_event_name") or "")
        ref = str(payload.get("session_id") or "").strip()
        cwd = str(payload.get("cwd") or "")
        model = str(payload.get("model") or "").strip() or None
        agent_id = payload.get("agent_id")
        transcript = str(payload.get("transcript_path") or "").strip() or None
        turn_key = (
            str(payload.get("prompt_id") or payload.get("turn_id") or "").strip() or None
            if event in _TURN_EVENTS
            else None
        )
        if not ref:
            return HookEvent(
                host=self.host_id, kind=HookEventKind.NOOP, host_ref="", raw_event=event
            )

        if event == "SessionStart":
            return HookEvent(
                host=self.host_id,
                kind=HookEventKind.START,
                host_ref=ref,
                cwd=cwd,
                model=model,
                agent_id=agent_id,
                transcript_path=transcript,
                source=str(payload.get("source") or "").strip() or None,
                raw_event=event,
            )
        if event == "SessionEnd":
            return HookEvent(
                host=self.host_id,
                kind=HookEventKind.CLOSE,
                host_ref=ref,
                cwd=cwd,
                agent_id=agent_id,
                transcript_path=transcript,
                raw_event=event,
            )
        if event == "UserPromptSubmit":
            prompt = str(payload.get("prompt") or "").strip() or None
            return HookEvent(
                host=self.host_id,
                kind=HookEventKind.ATTENTION,
                host_ref=ref,
                cwd=cwd,
                attention="working",
                prompt=prompt,
                turn_key=turn_key,
                model=model,
                agent_id=agent_id,
                transcript_path=transcript,
                raw_event=event,
            )
        if event == "PostToolUse":
            return HookEvent(
                host=self.host_id,
                kind=HookEventKind.ATTENTION,
                host_ref=ref,
                cwd=cwd,
                attention="working",
                model=model,
                agent_id=agent_id,
                transcript_path=transcript,
                raw_event=event,
            )
        if event == "PermissionRequest":
            return HookEvent(
                host=self.host_id,
                kind=HookEventKind.ATTENTION,
                host_ref=ref,
                cwd=cwd,
                attention="blocked",
                blocked_on="permission",
                model=model,
                agent_id=agent_id,
                transcript_path=transcript,
                raw_event=event,
            )
        if event == "Stop":
            reply = str(payload.get("last_assistant_message") or "").strip() or None
            return HookEvent(
                host=self.host_id,
                kind=HookEventKind.ATTENTION,
                host_ref=ref,
                cwd=cwd,
                attention="your_turn",
                reply=reply,
                turn_key=turn_key,
                model=model,
                agent_id=agent_id,
                transcript_path=transcript,
                is_turn_end=True,
                raw_event=event,
            )
        if event == "Interrupt":
            return HookEvent(
                host=self.host_id,
                kind=HookEventKind.ATTENTION,
                host_ref=ref,
                cwd=cwd,
                attention="your_turn",
                turn_key=turn_key,
                model=model,
                agent_id=agent_id,
                transcript_path=transcript,
                is_turn_end=True,
                raw_event=event,
            )
        return HookEvent(
            host=self.host_id,
            kind=HookEventKind.NOOP,
            host_ref=ref,
            cwd=cwd,
            agent_id=agent_id,
            raw_event=event,
        )

    def format_start_output(self, context: str) -> StartOutput:
        return StartOutput(
            stdout_payload={
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": context,
                }
            }
        )

    def events(self, payload: dict[str, Any], *, keep: Kept | None = None) -> tuple[Event, ...]:
        name = str(payload.get("hook_event_name") or "")
        rule, session = DELIVERY.events.get(name), _text(payload, "session_id")
        if rule is None or session is None:
            return ()
        agent, kind = _text(payload, "agent_id"), rule.kinds[0]
        refused = kind is EventKind.ENDING and payload.get("stop_hook_active") is True
        cwd = str(payload.get("cwd") or "")
        calls: tuple[Call, ...] = ()
        if kind in (EventKind.CALL_ASKED, EventKind.CALLS_SETTLED):
            calls = (
                DELIVERY.call(
                    str(payload.get("tool_name") or ""),
                    _text(payload, "tool_use_id"),
                    payload.get("tool_input"),
                    scope=session,
                    cwd=cwd,
                    keep=keep,
                ),
            )
        event = Event(
            kind=kind,
            host=self.host_id,
            host_event=name,
            reader=Reader(session, agent, _text(payload, "agent_type") if agent else None),
            cwd=cwd,
            carries=frozenset() if refused else rule.carries,
            transcript=_text(payload, "agent_transcript_path" if agent else "transcript_path"),
            cause=_CAUSES.get(str(payload.get("source") or "")),
            said=_text(
                payload, "prompt" if kind is EventKind.PROMPTED else "last_assistant_message"
            ),
            calls=calls,
            already_refused=refused,
        )
        return with_asked(event)

    def answer(self, event: Event, outputs: Sequence[Output]) -> dict[str, Any] | None:
        texts = told(DELIVERY, event, outputs)
        if not texts:
            return None
        if OutputKind.REFUSE_END in texts:
            return {"decision": "block", "reason": texts[OutputKind.REFUSE_END]}
        said: dict[str, Any] = {"hookEventName": event.host_event}
        context = texts.get(OutputKind.START_CONTEXT) or texts.get(OutputKind.STEP_CONTEXT)
        if context is not None:
            said["additionalContext"] = context
        if OutputKind.REFUSE_CALL in texts:
            said["permissionDecision"] = "deny"
            said["permissionDecisionReason"] = texts[OutputKind.REFUSE_CALL]
        return {"hookSpecificOutput": said}

    def news(self, event: Event, since: int | None) -> None:
        """None: what is in a transcript of Codex is not known here."""
        del event, since

    def live_sessions(self) -> list[LiveSession]:
        return []

    def hooks_config(
        self, command: str, *, relay: str | None = None, boundary: str | None = None
    ) -> dict[str, Any]:
        del relay, boundary
        events = (
            ("SessionStart", 10),
            ("UserPromptSubmit", 15),
            ("PostToolUse", 15),
            ("PermissionRequest", 15),
            ("Stop", 30),
            ("Interrupt", 15),
            ("SessionEnd", 5),
        )
        return {
            event: [
                {"hooks": [self._entry(command, timeout=timeout, opens=event == "SessionStart")]}
            ]
            for event, timeout in events
        }

    def delivering_hooks(
        self,
        command: str,
        delivering: Delivering,
        *,
        relay: str | None = None,
        boundary: str | None = None,
    ) -> dict[str, Any]:
        # Deferred import: a hook writes no settings.
        from agent_harness_adapters.registration import entries

        block: dict[str, list[dict[str, Any]]] = {}
        for e in entries(DELIVERY, delivering, opening="SessionStart"):
            made = self._entry(command, *e.options, timeout=e.timeout_s, opens=e.opens)
            # A regular expression here, looked for anywhere in the name.
            group = {"matcher": f"^({'|'.join(e.tools)})$"} if e.tools else {}
            block.setdefault(e.event, []).append({**group, "hooks": [made]})
        observing = self.hooks_config(command, relay=relay, boundary=boundary)
        return block | {e: groups for e, groups in observing.items() if e not in block}

    def _entry(
        self, command: str, *options: str, timeout: int, opens: bool = False
    ) -> dict[str, Any]:
        words = " ".join((command, "--host", self.host_id, *options))
        entry: dict[str, Any] = {"type": "command", "command": words, "timeout": timeout}
        if opens:
            entry["additionalContextLimit"] = _START_LIMIT
        return entry


ADAPTER = CodexHost()
