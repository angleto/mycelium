"""Gemini CLI host adapter (docs/adr/0078, amendment of 2026-12-17).

Hook names verified against ``packages/core/src/hooks/types.ts`` (rev. 5285d2a)
and caller-supplied ``--session-id`` against ``config.ts:440``: turn start is
``BeforeAgent``, post-tool is ``AfterTool``, permission wait is ``Notification``
with ``notification_type == "ToolPermission"``, and turn end is ``AfterAgent``.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from typing import Any

from agent_harness_adapters.adapter import LastSent
from agent_harness_adapters.delivery import (
    EventKind,
    HostDelivery,
    HostEvent,
    OutputKind,
    Receipt,
    StartCause,
    TextRule,
)
from agent_harness_adapters.vocabulary import (
    HookEvent,
    HookEventKind,
    HostCapabilities,
    HostId,
    LiveSession,
    StartOutput,
)

_BLOCKING_NOTIFICATIONS: dict[str, tuple[str, str]] = {
    "ToolPermission": ("blocked", "permission"),
    "permission_prompt": ("blocked", "permission"),
    "UserInput": ("blocked", "question"),
    "elicitation_dialog": ("blocked", "question"),
}


#: The reference gives no limit, and what a transcript looks like was not
#: seen (hooks reference, read on 26 December 2026; Gemini CLI was not run).
_CONTEXT = TextRule(limit=None, receipt=Receipt.NONE)
_REFUSAL = TextRule(limit=None, receipt=Receipt.ITSELF)

DELIVERY = HostDelivery(
    events={
        "SessionStart": HostEvent((EventKind.STARTED,), frozenset({OutputKind.START_CONTEXT})),
        # It comes before the compaction, and takes no text.
        "PreCompress": HostEvent((EventKind.STARTED,)),
        # A text added here is for the turn only.
        "BeforeAgent": HostEvent(
            (EventKind.PROMPTED,), frozenset({OutputKind.STEP_CONTEXT}), passing=True
        ),
        "BeforeTool": HostEvent((EventKind.CALL_ASKED,), frozenset({OutputKind.REFUSE_CALL})),
        "AfterTool": HostEvent((EventKind.CALLS_SETTLED,), frozenset({OutputKind.STEP_CONTEXT})),
        "AfterAgent": HostEvent((EventKind.ENDING,), frozenset({OutputKind.REFUSE_END})),
    },
    outputs={
        OutputKind.START_CONTEXT: _CONTEXT,
        OutputKind.STEP_CONTEXT: _CONTEXT,
        OutputKind.REFUSE_CALL: _REFUSAL,
        OutputKind.REFUSE_END: _REFUSAL,
    },
    causes=frozenset(
        {StartCause.STARTUP, StartCause.RESUME, StartCause.CLEAR, StartCause.COMPACTION}
    ),
    # No event of a subagent is documented.
    subagents=False,
)


class GeminiCliHost:
    """Host adapter for Google Gemini CLI."""

    host_id: str = HostId.GEMINI_CLI.value
    display_name: str = "Gemini CLI"
    binary_name: str = "gemini"
    capabilities: HostCapabilities = HostCapabilities(
        live_registry=False,
        lifecycle_events=True,
        context_injection=True,
        wake=False,
        usage_export=True,
        hub_session_id=True,
    )
    delivery: HostDelivery = DELIVERY
    hook_events: frozenset[str] = frozenset(
        {
            "SessionStart",
            "SessionEnd",
            "BeforeAgent",
            "AfterTool",
            "Notification",
            "AfterAgent",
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
        if event == "BeforeAgent":
            prompt = str(payload.get("prompt") or "").strip() or None
            turn_key = str(payload.get("prompt_id") or "").strip() or None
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
        if event == "AfterTool":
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
        if event == "Notification":
            kind = str(payload.get("notification_type") or "")
            if kind == "idle_prompt":
                return HookEvent(
                    host=self.host_id,
                    kind=HookEventKind.PERSON_IDLE,
                    host_ref=ref,
                    cwd=cwd,
                    agent_id=agent_id,
                    raw_event=event,
                )
            mapped = _BLOCKING_NOTIFICATIONS.get(kind)
            if mapped is not None:
                return HookEvent(
                    host=self.host_id,
                    kind=HookEventKind.ATTENTION,
                    host_ref=ref,
                    cwd=cwd,
                    attention=mapped[0],
                    blocked_on=mapped[1],
                    model=model,
                    agent_id=agent_id,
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
        if event == "AfterAgent":
            reply = (
                str(
                    payload.get("prompt_response") or payload.get("last_assistant_message") or ""
                ).strip()
                or None
            )
            turn_key = str(payload.get("prompt_id") or "").strip() or None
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
        # Seconds here, milliseconds in the file (``hookRunner.ts``, rev.
        # 5285d2a): the hook takes about 230 ms, and was killed at 10 to 30.
        events = (
            ("SessionStart", 10),
            ("BeforeAgent", 15),
            ("AfterTool", 15),
            ("Notification", 15),
            ("AfterAgent", 30),
            ("SessionEnd", 5),
        )
        return {
            event: [{"hooks": [{"type": "command", "command": cmd, "timeout": seconds * 1000}]}]
            for event, seconds in events
        }


ADAPTER = GeminiCliHost()
