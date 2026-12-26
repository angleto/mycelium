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

import hashlib
import json
import shutil
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent_harness_adapters.adapter import LastSent
from agent_harness_adapters.delivery import (
    Call,
    Event,
    EventKind,
    HostDelivery,
    HostEvent,
    Output,
    OutputKind,
    Reader,
    Receipt,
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

if TYPE_CHECKING:
    from agent_harness_adapters.records import News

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
    # SessionStart gives no reason, and no event tells a compaction.
    causes=frozenset(),
    subagents=True,
)


#: The tools that open the file they name, and whether they write it.
_FILE_TOOLS = {"read_file": False, "write_file": True, "edit_file": True}
_SHELL = "run_command"
#: The one reason a turn ends for of itself. At any other (the person stopped
#: it, an error) there is no end to refuse.
_ENDED_ITSELF = "NO_TOOL_CALL"


def _call(payload: dict[str, Any], conversation: str, cwd: str, keep: Kept | None) -> Call:
    given = payload.get("toolCall")
    row = given if isinstance(given, dict) else {}
    args = row.get("args")
    arguments = args if isinstance(args, dict) else {}
    tool, call_id = str(row.get("name") or ""), str(row.get("id") or "").strip() or None
    find: Callable[[], Touched] | None = None
    before: Callable[[], None] | None = None
    if tool in _FILE_TOOLS:
        find = partial(named, arguments.get("Path"), cwd, written=_FILE_TOOLS[tool])
    elif tool == _SHELL:
        # A call may have no id: what it was asked with names it then, which
        # is enough within one conversation, whose calls run in order.
        what = call_id or json.dumps(arguments, sort_keys=True, default=str)
        key = f"{conversation}/{what}"
        find, before = shell_call(arguments.get("CommandLine"), cwd, key, keep)
    return Call(tool, call_id, arguments, find_files=find, keep_before=before)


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
    path = Path(transcript_path)
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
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

    def is_present(self, *, which: Callable[[str], str | None] = shutil.which) -> bool:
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

    def events(
        self, payload: dict[str, Any], *, named_event: str | None = None, keep: Kept | None = None
    ) -> tuple[Event, ...]:
        # The entry's own word first: without a name in the payload, a call
        # asked and a call settled look the same.
        name = named_event or _infer_event_name(payload)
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
            calls = (_call(payload, conversation, cwd, keep),)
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
        commands = [c.arguments.get("CommandLine") for c in calls if c.tool == _SHELL]
        if kind is not EventKind.CALLS_SETTLED or not commands:
            return (event,)
        # Deferred import: only a step with a shell command can hold the kit's.
        from agent_harness_adapters.kit import with_asked

        return with_asked(event, commands)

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

        return agy.news(event, since)

    def live_sessions(self) -> list[LiveSession]:
        return []

    def hooks_config(
        self, command: str, *, relay: str | None = None, boundary: str | None = None
    ) -> dict[str, Any]:
        del relay, boundary
        cmd = f"{command} --host {self.host_id}"
        return {
            "SessionStart": [{"type": "command", "command": cmd, "timeout": 10}],
            "PreInvocation": [{"type": "command", "command": cmd, "timeout": 10}],
            "PostToolUse": [
                {
                    "matcher": ".*",
                    "hooks": [{"type": "command", "command": cmd, "timeout": 10}],
                }
            ],
            "Stop": [{"type": "command", "command": cmd, "timeout": 15}],
        }


ADAPTER = AgyHost()
