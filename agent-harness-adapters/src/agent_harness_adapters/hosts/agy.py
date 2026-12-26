"""Antigravity (``agy``) host adapter (docs/adr/0078, amendment of 2026-12-17).

Every field and behaviour here was measured live on ``agy 1.5.32`` (2026-12-17):

- Payloads and hook stdout use strict protojson camelCase: any unknown output
  key fails deserialisation and silently fails open, so ``SessionStart`` emits
  ``{"injectSteps": [{"systemMessage": {"systemMessage": ...}}]}``.
- Every payload carries both ``conversationId`` and ``rootConversationId``.
  Subagent hooks (``conversationId != rootConversationId``) return ``NOOP``
  while carrying ``agent_id`` and ``root_host_ref`` so they do not pollute the
  root session list.
- ``PreInvocation`` fires with ``invocationNum == 0`` and the same
  ``lastUserInput`` both on a fresh user prompt and again when a subagent
  replies. The second is dropped while the turn lasts (the digest the caller
  kept, ``LastSent``); once the turn has ended, the same words are a new prompt.
- ``Stop`` carries ``fullyIdle``: ``false`` while awaiting a subagent and
  ``true`` at real turn end. The final reply is not in the ``Stop`` payload
  and is read from the bounded tail of ``transcriptPath``
  (``transcript_full.jsonl``, latest ``PLANNER_RESPONSE`` with non-empty
  ``content`` after the turn's ``USER_INPUT``).
- ``agy 1.5.32`` exposes no live terminal process registry, no ``SessionEnd``,
  and no permission/idle ``Notification``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from agent_harness_adapters.adapter import LastSent, on_path
from agent_harness_adapters.delivery import (
    Call,
    Event,
    EventKind,
    HostDelivery,
    HostEvent,
    HostTool,
    Output,
    OutputKind,
    Reader,
    Receipt,
    TextRule,
    ToolKind,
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
    from agent_harness_adapters.records import News
    from agent_harness_adapters.registration import Delivering

#: Bounded byte window read from the tail of ``transcript_full.jsonl`` on Stop,
#: so a multi-megabyte session transcript never stalls the hook or blows memory.
_TRANSCRIPT_TAIL_BYTES = 262_144


#: No limit is documented, and none was met: a text of over 18,000
#: characters is whole in the transcript of one session, looked at in December
#: 2026.
_CONTEXT = TextRule(limit=None, receipt=Receipt.RECORD)
_REFUSAL = TextRule(limit=None, receipt=Receipt.ITSELF)

DELIVERY = HostDelivery(
    events={
        "SessionStart": HostEvent((EventKind.STARTED,), frozenset({OutputKind.START_CONTEXT})),
        # It comes before every step of the model. The first of a turn is the
        # prompt; at the others the calls of the step have settled, each told
        # already by its own PostToolUse, which takes no text.
        "PreInvocation": HostEvent(
            (EventKind.PROMPTED, EventKind.CALLS_SETTLED), frozenset({OutputKind.STEP_CONTEXT})
        ),
        "PreToolUse": HostEvent((EventKind.CALL_ASKED,), frozenset({OutputKind.REFUSE_CALL})),
        "PostToolUse": HostEvent((EventKind.CALLS_SETTLED,)),
        "Stop": HostEvent((EventKind.ENDING,), frozenset({OutputKind.REFUSE_END})),
    },
    outputs={
        OutputKind.START_CONTEXT: _CONTEXT,
        OutputKind.STEP_CONTEXT: _CONTEXT,
        OutputKind.REFUSE_CALL: _REFUSAL,
        OutputKind.REFUSE_END: _REFUSAL,
    },
    tools={
        "run_command": HostTool(ToolKind.SHELL, "CommandLine"),
        "read_file": HostTool(ToolKind.READ, "Path"),
        "write_file": HostTool(ToolKind.WRITE, "Path"),
        "edit_file": HostTool(ToolKind.WRITE, "Path"),
        "invoke_subagent": HostTool(ToolKind.DELEGATE),
    },
    # SessionStart gives no reason, and no event tells a compaction.
    causes=frozenset(),
    subagents=True,
)


#: The one reason a turn ends for of itself. At any other (the person stopped
#: it, an error) there is no end to refuse.
_ENDED_ITSELF = "NO_TOOL_CALL"


def _infer_event_name(payload: dict[str, Any]) -> str:
    """Identify the ``agy`` hook event from its protojson payload shape.

    ``agy 1.5.32`` passes ``hookEventName`` / ``eventName`` when set, and each
    hook type also has a distinct field signature when the event field is
    absent.
    """
    explicit = str(
        payload.get("hookEventName")
        or payload.get("eventName")
        or payload.get("hook_event_name")
        or ""
    ).strip()
    if explicit:
        return explicit
    if "terminationReason" in payload or "fullyIdle" in payload or "continuationActive" in payload:
        return "Stop"
    if "toolCall" in payload:
        return "PostToolUse"
    if "invocationNum" in payload or "lastUserInput" in payload:
        return "PreInvocation"
    if "workspacePaths" in payload or "artifactDirectoryPath" in payload:
        return "SessionStart"
    return ""


def _cwd_of(payload: dict[str, Any]) -> str:
    cwd = str(payload.get("cwd") or "").strip()
    if cwd:
        return cwd
    paths = payload.get("workspacePaths")
    if isinstance(paths, list) and paths:
        return str(paths[0] or "").strip()
    return ""


def _last_reply_from_transcript(transcript_path: str | None) -> tuple[str | None, str | None]:
    """Read the latest non-empty ``PLANNER_RESPONSE`` content and model of the
    last turn from the tail of ``transcript_full.jsonl``, bounded by
    ``_TRANSCRIPT_TAIL_BYTES``. A turn begins at its ``USER_INPUT``: one that
    ended in an error or was cancelled with no text has no reply, and the
    answer before it belongs to the turn before."""
    if not transcript_path:
        return None, None
    try:
        size = os.path.getsize(transcript_path)
        with open(transcript_path, "rb") as f:
            if size > _TRANSCRIPT_TAIL_BYTES:
                f.seek(size - _TRANSCRIPT_TAIL_BYTES)
                f.readline()  # discard partial first line after seek
            chunk = f.read(_TRANSCRIPT_TAIL_BYTES)
    except OSError:
        return None, None
    for raw_line in reversed(chunk.decode("utf-8", errors="replace").splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("type") == "USER_INPUT":
            return None, None
        if entry.get("type") != "PLANNER_RESPONSE":
            continue
        content = entry.get("content")
        if isinstance(content, str) and content.strip():
            model = str(entry.get("model") or "").strip() or None
            return content.strip(), model
    return None, None


class AgyHost:
    """Host adapter for Antigravity (``agy``)."""

    host_id: str = HostId.AGY.value
    display_name: str = "Antigravity (agy)"
    binary_name: str = "agy"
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
            "PreInvocation",
            "PostToolUse",
            "Stop",
        }
    )
    #: ``hooks.json`` maps the name of a hook to its events. Events at the top
    #: level make the loader skip the whole file, the person's hooks with it
    #: (``agy plugin validate --strict``, 1.5.32).
    hooks_key: str = "mycelium"

    def is_present(self, *, which: Callable[[str], str | None] = on_path) -> bool:
        return which(self.binary_name) is not None

    def parse_hook(self, payload: dict[str, Any], *, state: LastSent | None = None) -> HookEvent:
        event = _infer_event_name(payload)
        conv_id = str(payload.get("conversationId") or "").strip()
        root_id = str(payload.get("rootConversationId") or "").strip() or None
        cwd = _cwd_of(payload)
        model = str(payload.get("modelName") or payload.get("model") or "").strip() or None
        transcript = str(payload.get("transcriptPath") or "").strip() or None

        if not conv_id:
            return HookEvent(
                host=self.host_id, kind=HookEventKind.NOOP, host_ref="", raw_event=event
            )

        # Subagent conversations carry conversationId != rootConversationId
        # (measured on agy 1.5.32). Preserve correlation ids without creating
        # or overwriting the root session row.
        if root_id and conv_id != root_id:
            return HookEvent(
                host=self.host_id,
                kind=HookEventKind.NOOP,
                host_ref=conv_id,
                root_host_ref=root_id,
                agent_id=conv_id,
                cwd=cwd,
                model=model,
                transcript_path=transcript,
                raw_event=event,
            )

        if event == "SessionStart":
            return HookEvent(
                host=self.host_id,
                kind=HookEventKind.START,
                host_ref=conv_id,
                root_host_ref=root_id,
                cwd=cwd,
                model=model,
                transcript_path=transcript,
                raw_event=event,
            )

        if event == "PreInvocation":
            invocation_num = payload.get("invocationNum")
            raw_input = str(payload.get("lastUserInput") or "").strip()
            prompt: str | None = None
            prompt_hash: str | None = None
            if invocation_num == 0 and raw_input:
                # Deferred import: only a prompt is digested.
                import hashlib

                digest = hashlib.sha256(raw_input.encode("utf-8")).hexdigest()[:32]
                again = (
                    state is not None
                    and state.last_prompt_hash == digest
                    and not state.sent.startswith("your_turn")
                )
                if not again:
                    prompt = raw_input
                    prompt_hash = digest
            return HookEvent(
                host=self.host_id,
                kind=HookEventKind.ATTENTION,
                host_ref=conv_id,
                root_host_ref=root_id,
                cwd=cwd,
                attention="working",
                prompt=prompt,
                prompt_hash=prompt_hash,
                model=model,
                transcript_path=transcript,
                raw_event=event,
            )

        if event in ("PostToolUse", "PreToolUse", "PostInvocation"):
            return HookEvent(
                host=self.host_id,
                kind=HookEventKind.ATTENTION,
                host_ref=conv_id,
                root_host_ref=root_id,
                cwd=cwd,
                attention="working",
                model=model,
                transcript_path=transcript,
                raw_event=event,
            )

        if event == "Stop":
            # fullyIdle is false when the root session pauses waiting for an
            # asynchronous subagent (measured on agy 1.5.32); do not flip the
            # session to your_turn prematurely.
            if payload.get("fullyIdle") is False:
                return HookEvent(
                    host=self.host_id,
                    kind=HookEventKind.NOOP,
                    host_ref=conv_id,
                    root_host_ref=root_id,
                    cwd=cwd,
                    model=model,
                    transcript_path=transcript,
                    raw_event=event,
                )
            reply, transcript_model = _last_reply_from_transcript(transcript)
            return HookEvent(
                host=self.host_id,
                kind=HookEventKind.ATTENTION,
                host_ref=conv_id,
                root_host_ref=root_id,
                cwd=cwd,
                attention="your_turn",
                reply=reply,
                model=model or transcript_model,
                transcript_path=transcript,
                is_turn_end=True,
                raw_event=event,
            )

        return HookEvent(
            host=self.host_id,
            kind=HookEventKind.NOOP,
            host_ref=conv_id,
            root_host_ref=root_id,
            cwd=cwd,
            model=model,
            transcript_path=transcript,
            raw_event=event,
        )

    def format_start_output(self, context: str) -> StartOutput:
        return StartOutput(
            stdout_payload={"injectSteps": [{"systemMessage": {"systemMessage": context}}]}
        )

    def events(self, payload: dict[str, Any], *, keep: Kept | None = None) -> tuple[Event, ...]:
        name = _infer_event_name(payload)
        rule = DELIVERY.events.get(name)
        conversation = str(payload.get("conversationId") or "").strip()
        if rule is None or not conversation:
            return ()
        if name == "Stop" and payload.get("fullyIdle") is False:
            return ()  # waiting for a subagent: nothing ends
        root = str(payload.get("rootConversationId") or "").strip() or conversation
        cwd = _cwd_of(payload)
        kind, said = rule.kinds[0], None
        if name == "PreInvocation":
            said = str(payload.get("lastUserInput") or "").strip() or None
            if payload.get("invocationNum") != 0 or said is None:
                kind, said = EventKind.CALLS_SETTLED, None
        calls: tuple[Call, ...] = ()
        if name in ("PreToolUse", "PostToolUse"):
            asked = payload.get("toolCall")
            row = asked if isinstance(asked, dict) else {}
            calls = (
                DELIVERY.call(
                    str(row.get("name") or ""),
                    str(row.get("id") or "").strip() or None,
                    row.get("args"),
                    scope=conversation,
                    cwd=cwd,
                    keep=keep,
                ),
            )
        refused = name == "Stop" and payload.get("continuationActive") is True
        itself = str(payload.get("terminationReason") or _ENDED_ITSELF) == _ENDED_ITSELF
        event = Event(
            kind=kind,
            host=self.host_id,
            host_event=name,
            reader=Reader(root, conversation if conversation != root else None),
            cwd=cwd,
            carries=frozenset() if refused or not itself else rule.carries,
            transcript=str(payload.get("transcriptPath") or "").strip() or None,
            said=said,
            calls=calls,
            already_refused=refused,
        )
        return with_asked(event)

    def answer(self, event: Event, outputs: Sequence[Output]) -> dict[str, Any] | None:
        """In the form agy takes it: one key it does not know, and the whole
        answer is dropped without a word."""
        texts = told(DELIVERY, event, outputs)
        if not texts:
            return None
        if OutputKind.REFUSE_CALL in texts:
            return {"decision": "deny", "reason": texts[OutputKind.REFUSE_CALL]}
        if OutputKind.REFUSE_END in texts:
            return {"decision": "continue", "reason": texts[OutputKind.REFUSE_END]}
        return {"injectSteps": [{"systemMessage": {"systemMessage": t}} for t in texts.values()]}

    def news(self, event: Event, since: int | None) -> News | None:
        if event.transcript is None:
            return None
        # Deferred import: a transcript is read only when something was sent
        # and is not known to have arrived.
        from agent_harness_adapters.records import agy

        return agy.news(event, since, DELIVERY)

    def live_sessions(self) -> list[LiveSession]:
        return []

    def hooks_config(
        self, command: str, *, relay: str | None = None, boundary: str | None = None
    ) -> dict[str, Any]:
        del relay, boundary
        return {
            event: [self._form(event, self._entry(command, timeout=timeout), None)]
            for event, timeout in (
                ("SessionStart", 10),
                ("PreInvocation", 10),
                ("PostToolUse", 10),
                ("Stop", 15),
            )
        }

    def delivering_hooks(
        self,
        command: str,
        delivering: Delivering,
        *,
        relay: str | None = None,
        boundary: str | None = None,
    ) -> dict[str, Any]:
        del relay, boundary
        # Deferred import: a hook writes no settings.
        from agent_harness_adapters.registration import entries

        block: dict[str, list[dict[str, Any]]] = {}
        for e in entries(DELIVERY, delivering, opening="SessionStart"):
            # The payload may not name its event, and a call that is asked
            # looks like one that has settled: the entry says which it is.
            options = (delivering.event_option, e.event, *e.options)
            made = self._entry(command, *options, timeout=e.timeout_s)
            block.setdefault(e.event, []).append(self._form(e.event, made, e.tools))
        return block

    def _entry(self, command: str, *options: str, timeout: int) -> dict[str, Any]:
        words = " ".join((command, "--host", self.host_id, *options))
        return {"type": "command", "command": words, "timeout": timeout}

    def _form(
        self, event: str, entry: dict[str, Any], tools: tuple[str, ...] | None
    ) -> dict[str, Any]:
        """Only the events of a call take a matcher, and those need one."""
        if event not in ("PreToolUse", "PostToolUse"):
            return entry
        return {"matcher": f"^({'|'.join(tools)})$" if tools else ".*", "hooks": [entry]}


ADAPTER = AgyHost()
