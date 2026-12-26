"""Claude Code host adapter (docs/adr/0078)."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Collection, Sequence
from typing import TYPE_CHECKING, Any

from agent_harness_adapters.adapter import HostRegistryError, LastSent, on_path
from agent_harness_adapters.delivery import (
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
    StartCopies,
    TextRule,
    ToolKind,
    Unit,
    told,
    with_asked,
)
from agent_harness_adapters.files import Kept
from agent_harness_adapters.vocabulary import (
    LIVE_STATUSES,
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

_REGISTRY_COMMAND = ("claude", "agents", "--json")

#: ``claude agents --json`` measured at 0.5 to 0.7 s; ten is a bound for a
#: loaded machine, not an expectation.
REGISTRY_TIMEOUT_S = 10.0

_BLOCKING_NOTIFICATIONS: dict[str, tuple[str, str]] = {
    "permission_prompt": ("blocked", "permission"),
    "elicitation_dialog": ("blocked", "question"),
    "elicitation_url_dialog": ("blocked", "question"),
}

_IDLE_NOTIFICATION = "idle_prompt"
_TURN_EVENTS = frozenset({"UserPromptSubmit", "Stop", "StopFailure"})

#: How much of the end of the transcript is read for the person's last
#: prompt: the first size, and the second only when the first holds none. A
#: transcript is append-only JSON lines and the prompt is near its end, but a
#: turn can write more than 8 MiB after it (1 of 2,394 turns on one machine),
#: and that turn's end would then begin no wait. Past 64 MiB it still would:
#: the bound is the memory a hook may take.
_TAIL_BYTES = (8 * 1024 * 1024, 64 * 1024 * 1024)

#: The origin the transcript gives a prompt the person typed. Claude Code
#: writes it in two fields, ``turnOrigin`` and ``origin.kind``; neither is
#: documented. Counted over every transcript on one machine, 21 December
#: 2026 (2.1.331 to 2.1.353): ``human`` on 3,381 prompts typed or accepted
#: by the person; ``task_notification``, ``peer``, ``scheduled``,
#: ``system``, ``auto_continuation`` and ``sdk`` on the rest; neither field
#: only on what is no prompt at all (a compaction's summary, a reminder, a
#: local command's output).
_PERSON = "human"


def person_prompt_at(transcript_path: str | None) -> str | None:
    """When the person last prompted in the session, from the end of its
    transcript, as the transcript writes it (ISO 8601).

    Why the transcript, and at the end of a turn: a background task's
    notification fires ``UserPromptSubmit`` like a prompt of the person,
    with no field telling the two apart, and the prompt's entry, which does,
    is written after that hook has run (measured on Claude Code 2.1.353, 21
    December 2026, in a synchronous and an asynchronous hook: 0 of 4). By
    ``Stop``, or a permission prompt, the turn's prompt is in the file.

    A transcript whose prompts carry no origin at all (a release that drops
    the fields, or writes them in another shape) is read as before origins
    existed: its last prompt is the person's. Wrong for a background
    notification, as every prompt was before, and never silent about a
    prompt of the person.

    Nothing the file holds raises: the time travels with the report that the
    session waits, and a line this cannot read must not lose the report."""
    if not transcript_path:
        return None
    found: str | None = None
    for window in _TAIL_BYTES:
        try:
            with open(transcript_path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - window))
                tail = f.read()
        except OSError:
            return None
        found = _last_person_prompt(tail)
        if found is not None or size <= window:
            break
    return found


def _last_person_prompt(tail: bytes) -> str | None:
    unmarked: str | None = None
    marked = False
    for line in reversed(tail.splitlines()):
        if b'"type":"user"' not in line:
            continue
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue  # the first line of the window, cut in half, or no entry
        if not isinstance(entry, dict) or entry.get("isSidechain") or entry.get("isMeta"):
            continue
        stamp = entry.get("timestamp")
        if not isinstance(stamp, str) or not entry.get("promptId"):
            continue
        origin, message = entry.get("origin"), entry.get("message")
        kinds = [entry.get("turnOrigin"), origin.get("kind") if isinstance(origin, dict) else None]
        if _PERSON in kinds:
            return stamp
        if any(isinstance(k, str) for k in kinds):
            marked = True
        elif (
            unmarked is None
            and isinstance(message, dict)
            and isinstance(message.get("content"), str)
        ):
            unmarked = stamp
    return None if marked else unmarked


#: The events and how each hook runs: ``(event, is_async, timeout in seconds,
#: whether it is the boundary rule's own entry)``. SessionStart is synchronous
#: because it hands the agent its join key in the session's context, which an
#: async hook cannot; SessionEnd because the process is exiting and an async
#: child can be killed with it. Every other event is async: it must never make
#: the person wait.
CLAUDE_HOOK_EVENTS: tuple[tuple[str, bool, int, bool], ...] = (
    ("SessionStart", False, 10, False),
    ("UserPromptSubmit", True, 15, False),
    ("PostToolUse", True, 15, False),
    # A tool call that failed fires this instead of PostToolUse: the session
    # is still working, and the reset shadow marks the next prompt as one
    # that follows a failure.
    ("PostToolUseFailure", True, 15, False),
    ("Notification", True, 15, False),
    ("Stop", True, 30, False),
    # The boundary rule (docs/adr/0119): synchronous, because only a
    # synchronous Stop hook can keep the turn going to ask for the handoff.
    # Outside arm B of the restart experiment it reads one state file and
    # answers nothing; in arm B it reads the turn's end of the transcript
    # and asks the server once, within the hook timeout of the CLI (4 s).
    ("Stop", False, 15, True),
    ("StopFailure", True, 15, False),
    ("SessionEnd", False, 5, False),
    # Only the reset shadow reads it (docs/adr/0081): the payload's
    # ``trigger`` is the one place a manual compaction is told from an
    # automatic one.
    ("PreCompact", True, 5, False),
)


#: Each context string is measured alone, several hooks for one event
#: included (hooks reference, read on 26 December 2026). Run on 2.1.358: one
#: of 10,000 characters arrived whole and one of 10,001 as a preview.
_CONTEXT = TextRule(
    limit=Limit(10_000, Unit.CHARACTERS, CountedOn.TEXT, Over.PREVIEW),
    receipt=Receipt.RECORD,
)
#: The reference gives the reason of a refusal no limit, and in the same run
#: two of 12,000 characters arrived whole, a call's and a turn's.
_REFUSAL = TextRule(limit=None, receipt=Receipt.ITSELF)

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
        # Not PostToolUse and PostToolUseFailure, which are one process for
        # each call: the batch has them all, those that failed included.
        "PostToolBatch": HostEvent(
            (EventKind.CALLS_SETTLED,), frozenset({OutputKind.STEP_CONTEXT})
        ),
        "Stop": _END,
        "SubagentStop": _END,
    },
    outputs={
        OutputKind.START_CONTEXT: _CONTEXT,
        OutputKind.STEP_CONTEXT: _CONTEXT,
        OutputKind.REFUSE_CALL: _REFUSAL,
        OutputKind.REFUSE_END: _REFUSAL,
    },
    tools={
        "Bash": HostTool(ToolKind.SHELL, "command"),
        "Read": HostTool(ToolKind.READ, "file_path"),
        "Write": HostTool(ToolKind.WRITE, "file_path"),
        "Edit": HostTool(ToolKind.WRITE, "file_path"),
        "MultiEdit": HostTool(ToolKind.WRITE, "file_path"),
        "NotebookEdit": HostTool(ToolKind.WRITE, "notebook_path"),
        # The second is the name it had before.
        "Agent": HostTool(ToolKind.DELEGATE),
        "Task": HostTool(ToolKind.DELEGATE),
    },
    causes=frozenset(StartCause),
    subagents=True,
    # A text holds 10,000 characters. Chosen from what one person's methods
    # hand over (docs/adr/0134): a session wants one text, a subagent three at
    # the median and five at the 90th percentile.
    start_copies=StartCopies(session=2, subagent=4),
)


#: ``SessionStart``'s word for each cause. ``SubagentStart`` gives none, and
#: runs again when a subagent is taken up again.
_CAUSES = {
    "startup": StartCause.STARTUP,
    "resume": StartCause.RESUME,
    "clear": StartCause.CLEAR,
    "compact": StartCause.COMPACTION,
    "fork": StartCause.FORK,
}

#: Which output a hook's event stands for in the transcript.
_OUTPUT_OF = {
    "SessionStart": OutputKind.START_CONTEXT,
    "SubagentStart": OutputKind.START_CONTEXT,
    "UserPromptSubmit": OutputKind.STEP_CONTEXT,
    "PreToolUse": OutputKind.STEP_CONTEXT,
    "PostToolUse": OutputKind.STEP_CONTEXT,
    "PostToolUseFailure": OutputKind.STEP_CONTEXT,
    "PostToolBatch": OutputKind.STEP_CONTEXT,
}


def _text(payload: dict[str, Any], key: str) -> str | None:
    return str(payload.get(key) or "").strip() or None


def record_of(payload: dict[str, Any], agent: str | None) -> str | None:
    """The transcript of the reader itself. Every payload names the session's,
    a subagent's too, and only ``SubagentStop`` names the subagent's own, which
    is kept beside it."""
    whole = _text(payload, "transcript_path")
    if agent is None:
        return whole and os.path.expanduser(whole)
    own = _text(payload, "agent_transcript_path")
    if own is not None:
        return os.path.expanduser(own)
    if whole is None or not agent.replace("-", "").replace("_", "").isalnum():
        return None  # a name that is no name of a file
    beside = os.path.expanduser(whole).removesuffix(".jsonl")
    return os.path.join(beside, "subagents", f"agent-{agent}.jsonl")


def parse_registry(raw: str) -> list[LiveSession]:
    """Parse ``claude agents --json`` output, rejecting unknown shapes loudly."""
    cmd = " ".join(_REGISTRY_COMMAND)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HostRegistryError("the session registry did not answer JSON", cmd) from exc
    if not isinstance(data, list):
        raise HostRegistryError("the session registry did not answer a list", cmd)
    out: list[LiveSession] = []
    for row in data:
        if not isinstance(row, dict) or "cwd" not in row or "kind" not in row:
            raise HostRegistryError("a registry row has no cwd or kind", cmd)
        status = row.get("status")
        if status is not None and status not in LIVE_STATUSES:
            # A new status is a new meaning; showing it as one of ours would
            # be a guess about whether the person is needed.
            raise HostRegistryError(f"unknown session status {status!r}", cmd)
        ref = row.get("sessionId")
        if not ref:
            continue  # a dispatched session that has not started yet
        pid = row.get("pid")
        out.append(
            LiveSession(
                host_ref=str(ref),
                pid=int(pid) if isinstance(pid, int) else None,
                cwd=str(row["cwd"]),
                kind=str(row["kind"]),
                status=status,
                waiting_for=(str(row["waitingFor"]) if row.get("waitingFor") else None),
                name=(str(row["name"]) if row.get("name") else None),
                agent=HostId.CLAUDE_CODE.value,
            )
        )
    return out


def _entry(command: str, *options: str | None, timeout: int) -> dict[str, Any]:
    words = " ".join((command, *(o for o in options if o)))
    return {"type": "command", "command": words, "timeout": timeout}


def _observing(
    command: str,
    *,
    relay: str | None = None,
    boundary: str | None = None,
    but_for: Collection[str] = (),
) -> dict[str, list[dict[str, Any]]]:
    """The entries of :data:`CLAUDE_HOOK_EVENTS`, without the reports of the
    events in ``but_for``."""
    block: dict[str, list[dict[str, Any]]] = {}
    for event, is_async, timeout, is_boundary in CLAUDE_HOOK_EVENTS:
        if boundary is None if is_boundary else event in but_for:
            continue
        option = boundary if is_boundary else relay if event == "SessionStart" else None
        entry = _entry(command, option, timeout=timeout)
        if is_async:
            entry["async"] = True
        block.setdefault(event, []).append({"hooks": [entry]})
    return block


class ClaudeCodeHost:
    """Host adapter for Claude Code CLI."""

    host_id: str = HostId.CLAUDE_CODE.value
    display_name: str = "Claude Code"
    binary_name: str = "claude"
    capabilities: HostCapabilities = HostCapabilities(
        live_registry=True,
        lifecycle_events=True,
        context_injection=True,
        wake=True,
        usage_export=True,
        hub_session_id=True,
    )
    delivery: HostDelivery = DELIVERY
    hook_events: frozenset[str] = frozenset(
        {
            "SessionStart",
            "SessionEnd",
            "UserPromptSubmit",
            "PostToolUse",
            "PostToolUseFailure",
            "Notification",
            "Stop",
            "StopFailure",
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
            str(payload.get("prompt_id") or "").strip() or None if event in _TURN_EVENTS else None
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
                reports_person_prompts=True,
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
        if event in ("PostToolUse", "PostToolUseFailure", "PostToolBatch"):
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
            if kind == _IDLE_NOTIFICATION:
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
                    person_prompt_at=person_prompt_at(transcript),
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
                person_prompt_at=person_prompt_at(transcript),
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
                person_prompt_at=person_prompt_at(transcript),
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
            },
            env_file_var="CLAUDE_ENV_FILE",
        )

    def events(self, payload: dict[str, Any], *, keep: Kept | None = None) -> tuple[Event, ...]:
        name = str(payload.get("hook_event_name") or "")
        rule, session = DELIVERY.events.get(name), _text(payload, "session_id")
        if rule is None or session is None:
            return ()
        agent = _text(payload, "agent_id")
        kind = rule.kinds[0]
        # An end refused once in a turn is not refused again: the host would
        # go round up to eight times before it stopped listening.
        refused = kind is EventKind.ENDING and payload.get("stop_hook_active") is True
        reader = Reader(session, agent, _text(payload, "agent_type") if agent else None)
        cwd = str(payload.get("cwd") or "")
        batch = payload.get("tool_calls")
        rows: list[Any] = []
        if kind is EventKind.CALL_ASKED:
            rows = [payload]
        elif kind is EventKind.CALLS_SETTLED and isinstance(batch, list):
            rows = batch
        calls = tuple(
            DELIVERY.call(
                str(row.get("tool_name") or ""),
                _text(row, "tool_use_id"),
                row.get("tool_input"),
                scope=session,
                cwd=cwd,
                keep=keep,
            )
            for row in rows
            if isinstance(row, dict)
        )
        event = Event(
            kind=kind,
            host=self.host_id,
            host_event=name,
            reader=reader,
            cwd=cwd,
            carries=frozenset() if refused else rule.carries,
            passing=rule.passing,
            transcript=record_of(payload, agent),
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

    def news(self, event: Event, since: int | None) -> News | None:
        if event.transcript is None:
            return None
        # Deferred import: a transcript is read only when something was sent
        # and is not known to have arrived.
        from agent_harness_adapters.records import claude_code

        return claude_code.news(event, since, DELIVERY, _OUTPUT_OF)

    def live_sessions(self) -> list[LiveSession]:
        # Deferred import: 10 ms of processor that a hook has no use for.
        import subprocess

        cmd = " ".join(_REGISTRY_COMMAND)
        try:
            r = subprocess.run(  # noqa: S603  # argv is a literal list, no shell, no input from outside
                list(_REGISTRY_COMMAND),
                capture_output=True,
                text=True,
                timeout=REGISTRY_TIMEOUT_S,
                check=False,
            )
        except FileNotFoundError as exc:
            raise HostRegistryError("Claude Code is not installed here", cmd) from exc
        except subprocess.TimeoutExpired as exc:
            raise HostRegistryError(f"no answer in {REGISTRY_TIMEOUT_S:.0f} s", cmd) from exc
        if r.returncode != 0:
            raise HostRegistryError(f"exited {r.returncode}: {r.stderr.strip()[:200]}", cmd)
        return parse_registry(r.stdout)

    def hooks_config(
        self, command: str, *, relay: str | None = None, boundary: str | None = None
    ) -> dict[str, Any]:
        return _observing(command, relay=relay, boundary=boundary)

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
            made = _entry(command, *e.options, relay if e.opens else None, timeout=e.timeout_s)
            # A name of letters and bars is compared whole here.
            group = {"matcher": "|".join(e.tools)} if e.tools else {}
            block.setdefault(e.event, []).append({**group, "hooks": [made]})
        # The batch says once what PostToolUse says of every call of a step.
        said = {*DELIVERY.events, "PostToolUse"}
        for event, groups in _observing(command, boundary=boundary, but_for=said).items():
            block.setdefault(event, []).extend(groups)
        return block


ADAPTER = ClaudeCodeHost()
