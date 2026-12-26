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

import shutil
from collections.abc import Callable
from typing import Any

from agent_harness_adapters.adapter import LastSent
from agent_harness_adapters.delivery import (
    CountedOn,
    EventKind,
    HostDelivery,
    HostEvent,
    Limit,
    OutputKind,
    Over,
    Receipt,
    StartCause,
    TextRule,
    Unit,
)
from agent_harness_adapters.vocabulary import (
    HookEvent,
    HookEventKind,
    HostCapabilities,
    HostId,
    LiveSession,
    StartOutput,
)

_TURN_EVENTS = frozenset({"UserPromptSubmit", "Stop", "Interrupt"})


#: "Codex limits each model-visible hook-output message to roughly 2,500
#: tokens", and an entry may set another limit for its context (hooks
#: reference, read on 26 December 2026; Codex was not run).
_LIMIT = Limit(2_500, Unit.TOKENS, CountedOn.ENTRY, Over.PREVIEW)
#: The payload may name no transcript, and what a transcript looks like is
#: not promised and was not seen.
_CONTEXT = TextRule(limit=_LIMIT, receipt=Receipt.NONE)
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
    causes=frozenset(StartCause),
    # A subagent is named at its start and at its stop only: its calls carry
    # the parent's session id and nothing that says they are its own.
    subagents=False,
)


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

    def is_present(self, *, which: Callable[[str], str | None] = shutil.which) -> bool:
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

    def live_sessions(self) -> list[LiveSession]:
        return []

    def hooks_config(
        self, command: str, *, relay: str | None = None, boundary: str | None = None
    ) -> dict[str, Any]:
        del relay, boundary
        cmd = f"{command} --host {self.host_id}"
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
            event: [{"hooks": [{"type": "command", "command": cmd, "timeout": timeout}]}]
            for event, timeout in events
        }


ADAPTER = CodexHost()
