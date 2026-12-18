"""OpenAI Codex CLI host adapter (docs/adr/0078, amendment of 2026-12-17).

Hook payload schema verified against ``codex-rs/hooks/src/schema.rs`` and
``codex-rs/features/src/lib.rs`` (rev. c618b10): mirrors Claude Code's event
names except permission waits arrive on ``PermissionRequest`` rather than
``Notification``.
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
    "permission_prompt": ("blocked", "permission"),
    "elicitation_dialog": ("blocked", "question"),
}

_TURN_EVENTS = frozenset({"UserPromptSubmit", "Stop", "StopFailure"})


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
    hook_events: frozenset[str] = frozenset(
        {
            "SessionStart",
            "SessionEnd",
            "UserPromptSubmit",
            "PostToolUse",
            "PostToolUseFailure",
            "PermissionRequest",
            "Notification",
            "Stop",
            "StopFailure",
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
        if event in ("PostToolUse", "PostToolUseFailure"):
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
        if event == "StopFailure":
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
                failed=True,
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
            ("UserPromptSubmit", 15),
            ("PostToolUse", 15),
            ("PostToolUseFailure", 15),
            ("PermissionRequest", 15),
            ("Stop", 30),
            ("StopFailure", 15),
            ("SessionEnd", 5),
        )
        return {
            event: [{"hooks": [{"type": "command", "command": cmd, "timeout": timeout}]}]
            for event, timeout in events
        }


ADAPTER = CodexHost()
