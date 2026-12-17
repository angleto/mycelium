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

from mycelium_cli.agent_host import (
    HookEvent,
    HookEventKind,
    HookState,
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

    def is_present(self, *, which: Callable[[str], str | None] = shutil.which) -> bool:
        return which(self.binary_name) is not None

    def parse_hook(self, payload: dict[str, Any], *, state: HookState | None = None) -> HookEvent:
        del state
        event = str(payload.get("hook_event_name") or "")
        ref = str(payload.get("session_id") or "").strip()
        cwd = str(payload.get("cwd") or "")
        model = str(payload.get("model") or "").strip() or None
        agent_id = str(payload.get("agent_id") or "").strip() or None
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
            failed = (
                bool(payload.get("error"))
                or str(payload.get("stop_reason") or "").lower() == "error"
            )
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
                failed=failed,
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

    def hooks_config(self, command: str, *, relay: bool = False) -> dict[str, Any]:
        del relay
        cmd = f"{command} --host {self.host_id}"
        events = (
            ("SessionStart", 10),
            ("BeforeAgent", 15),
            ("AfterTool", 15),
            ("Notification", 15),
            ("AfterAgent", 30),
            ("SessionEnd", 5),
        )
        return {
            event: [{"hooks": [{"type": "command", "command": cmd, "timeout": timeout}]}]
            for event, timeout in events
        }


ADAPTER = GeminiCliHost()
