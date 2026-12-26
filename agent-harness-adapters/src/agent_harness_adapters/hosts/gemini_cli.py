"""Gemini CLI host adapter (docs/adr/0078, amendment of 2026-12-17).

Hook names verified against ``packages/core/src/hooks/types.ts`` (rev. 5285d2a)
and caller-supplied ``--session-id`` against ``config.ts:440``: turn start is
``BeforeAgent``, post-tool is ``AfterTool``, permission wait is ``Notification``
with ``notification_type == "ToolPermission"``, and turn end is ``AfterAgent``.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable, Sequence
from functools import partial
from typing import Any

from agent_harness_adapters.adapter import LastSent
from agent_harness_adapters.delivery import (
    Call,
    Event,
    EventKind,
    HostDelivery,
    HostEvent,
    Outcome,
    Output,
    OutputKind,
    Reader,
    Receipt,
    StartCause,
    TextRule,
    told,
)
from agent_harness_adapters.files import Kept, Touched, named, shell_call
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


#: The tools that open the file they name, and whether they write it.
_FILE_TOOLS = {"read_file": False, "write_file": True, "replace": True}
_SHELL = "run_shell_command"

_CAUSES = {
    "startup": StartCause.STARTUP,
    "resume": StartCause.RESUME,
    "clear": StartCause.CLEAR,
}


def _text(payload: dict[str, Any], key: str) -> str | None:
    return str(payload.get(key) or "").strip() or None


def _call(payload: dict[str, Any], session: str, cwd: str, keep: Kept | None) -> Call:
    """The payload names no call, so what it was asked with names it."""
    tool = str(payload.get("tool_name") or "")
    given, answered = payload.get("tool_input"), payload.get("tool_response")
    arguments = given if isinstance(given, dict) else {}
    find: Callable[[], Touched] | None = None
    before: Callable[[], None] | None = None
    if tool in _FILE_TOOLS:
        find = partial(named, arguments.get("file_path"), cwd, written=_FILE_TOOLS[tool])
    elif tool == _SHELL:
        key = f"{session}/{json.dumps(arguments, sort_keys=True, default=str)}"
        find, before = shell_call(arguments.get("command"), cwd, key, keep)
    failed = isinstance(answered, dict) and bool(answered.get("error"))
    outcome = Outcome.FAILED if failed else Outcome.UNKNOWN
    return Call(tool, None, arguments, outcome, find_files=find, keep_before=before)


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

    def events(
        self, payload: dict[str, Any], *, named_event: str | None = None, keep: Kept | None = None
    ) -> tuple[Event, ...]:
        name = str(payload.get("hook_event_name") or named_event or "")
        rule, session = DELIVERY.events.get(name), _text(payload, "session_id")
        if rule is None or session is None:
            return ()
        kind, compacts = rule.kinds[0], name == "PreCompress"
        refused = kind is EventKind.ENDING and payload.get("stop_hook_active") is True
        cwd = str(payload.get("cwd") or "")
        calls: tuple[Call, ...] = ()
        if kind in (EventKind.CALL_ASKED, EventKind.CALLS_SETTLED):
            calls = (_call(payload, session, cwd, keep),)
        source = str(payload.get("source") or "")
        event = Event(
            kind=kind,
            host=self.host_id,
            host_event=name,
            reader=Reader(session),
            cwd=cwd,
            carries=frozenset() if refused else rule.carries,
            passing=rule.passing,
            transcript=_text(payload, "transcript_path"),
            cause=StartCause.COMPACTION if compacts else _CAUSES.get(source),
            said=_text(payload, "prompt" if kind is EventKind.PROMPTED else "prompt_response"),
            calls=calls,
            already_refused=refused,
        )
        commands = [c.arguments.get("command") for c in calls if c.tool == _SHELL]
        if kind is not EventKind.CALLS_SETTLED or not commands:
            return (event,)
        # Deferred import: only a step with a shell command can hold the kit's.
        from agent_harness_adapters.kit import with_asked

        return with_asked(event, commands)

    def answer(self, event: Event, outputs: Sequence[Output]) -> dict[str, Any] | None:
        texts = told(DELIVERY, event, outputs)
        if not texts:
            return None
        for kind in (OutputKind.REFUSE_CALL, OutputKind.REFUSE_END):
            if kind in texts:
                return {"decision": "deny", "reason": texts[kind]}
        (context,) = texts.values()
        return {
            "hookSpecificOutput": {
                "hookEventName": event.host_event,
                "additionalContext": context,
            }
        }

    def news(self, event: Event, since: int | None) -> None:
        """None: what is in a transcript of Gemini CLI is not known here."""
        del event, since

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
