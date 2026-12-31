"""Claude Code's transcript, read for what reached a reader (docs/adr/0134,
decision 6). Its form is the host's own and may change with any release, so
what is not recognised here is not there: a text nobody finds stays sent.

Held on 2.1.335 to 2.1.358, and run on the last: a hook's text is an entry of
type ``attachment`` whose attachment is ``hook_additional_context``, with the
text whole, or the preview the host put in its place; a compaction is a
``system`` entry with subtype ``compact_boundary``, which lists by uuid the
entries it kept; a hook stopped at its time limit is an ``attachment`` whose
attachment is ``hook_cancelled`` and names the command. Counted on one
machine, 2.1.332 to 2.1.358: 19,230 of those name it, all those of the events
a hook delivers at among them. 64,740 name none, and are not told: whose hook
it was is not known."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple

from agent_harness_adapters.delivery import Event, HostDelivery, Outcome, OutputKind
from agent_harness_adapters.records import (
    Arrived,
    Cancelled,
    Compacted,
    Fact,
    News,
    Seen,
    Stepped,
    arrived,
    parse,
    read_added,
)

_CONTEXT = "hook_additional_context"
_CANCELLED = "hook_cancelled"
#: What a line has to hold to be parsed at all.
_MARKS = (
    b'"hook_additional_context"',
    b'"hook_cancelled"',
    b'"compact_boundary"',
    b'"assistant"',
    b'"tool_result"',
)
#: How far back the arguments of a call are looked for, when only its result
#: was added since the last reading.
_LOOK_BACK = 4_000_000


def news(
    event: Event, since: int | None, delivery: HostDelivery, output_of: Mapping[str, OutputKind]
) -> News | None:
    path = event.transcript
    if path is None:
        return None
    reading = _Reading(path, since or 0, event, delivery, output_of)
    read_to = read_added(path, since, _MARKS, reading.tell)
    return None if read_to is None else News(read_to, tuple(reading.facts))


class _Asked(NamedTuple):
    tool: str
    arguments: dict[str, Any]
    #: Where the session was when it asked.
    cwd: str


class _Reading:
    def __init__(
        self,
        path: str,
        since: int,
        event: Event,
        delivery: HostDelivery,
        output_of: Mapping[str, OutputKind],
    ) -> None:
        self.facts: list[Fact] = []
        self._path, self._since = path, since
        self._event, self._delivery, self._output_of = event, delivery, output_of
        self._whole_session = event.reader.agent is None
        self._asked: dict[str, _Asked] = {}
        self._answer: str | None = None

    def tell(self, entry: dict[str, Any]) -> None:
        if self._whole_session and entry.get("isSidechain") is True:
            return  # a subagent's own, wherever it is kept
        kind = entry.get("type")
        if kind == "attachment":
            self.facts += texts_of(entry, self._output_of) or _stopped(entry)
        elif kind == "system" and entry.get("subtype") == "compact_boundary":
            self.facts.append(Compacted(self._kept(entry)))
        elif kind == "assistant":
            self._stepped(entry)
        elif kind == "user":
            for block in _blocks(_message(entry)):
                if block.get("type") == "tool_result":
                    self._settled(block)

    def _stepped(self, entry: dict[str, Any]) -> None:
        answer = str(_message(entry).get("id") or "")
        # One answer is an entry for each of its blocks.
        if answer and answer != self._answer:
            self._answer = answer
            self.facts.append(Stepped(answer))
        self._asked.update(_asked_in(entry))

    def _settled(self, block: dict[str, Any]) -> None:
        call_id = str(block.get("tool_use_id") or "")
        if not call_id:
            return
        found = self._asked.pop(call_id, None) or self._before(call_id)
        if found is None:
            return
        # An error is a call that failed or one that was refused, and only the
        # words of the result tell which.
        outcome = Outcome.UNKNOWN if block.get("is_error") is True else Outcome.OK
        call = self._delivery.call(
            found.tool,
            call_id,
            found.arguments,
            outcome,
            scope=self._event.reader.session,
            cwd=found.cwd or self._event.cwd,
        )
        self.facts.append(Seen(call))

    def _before(self, call_id: str) -> _Asked | None:
        for line in _backwards(self._path, self._since, _LOOK_BACK):
            if call_id.encode() in line and b'"tool_use"' in line:
                entry = parse(line)
                found = _asked_in(entry).get(call_id) if entry is not None else None
                if found is not None:
                    return found
        return None

    def _kept(self, boundary: dict[str, Any]) -> tuple[str, ...]:
        meta = boundary.get("compactMetadata")
        listed = meta.get("preservedMessages") if isinstance(meta, dict) else None
        uuids = listed.get("uuids") if isinstance(listed, dict) else None
        wanted = {u for u in uuids if isinstance(u, str)} if isinstance(uuids, list) else set()
        kept: list[str] = []

        def look(entry: dict[str, Any]) -> None:
            if entry.get("uuid") in wanted:
                kept.extend(t.sha256 for t in texts_of(entry, self._output_of))

        if wanted:
            read_added(self._path, 0, (_CONTEXT.encode(),), look)
        return tuple(dict.fromkeys(kept))


def texts_of(entry: dict[str, Any], output_of: Mapping[str, OutputKind]) -> list[Arrived]:
    said = entry.get("attachment")
    if not isinstance(said, dict) or said.get("type") != _CONTEXT:
        return []
    given = said.get("content")
    texts = given if isinstance(given, list) else [given]
    output = output_of.get(str(said.get("hookEvent") or ""))
    return [arrived(output, t) for t in texts if isinstance(t, str)]


def _stopped(entry: dict[str, Any]) -> list[Cancelled]:
    said = entry.get("attachment")
    if not isinstance(said, dict) or said.get("type") != _CANCELLED:
        return []
    command = said.get("command")
    if not isinstance(command, str) or not command:
        return []
    return [Cancelled(str(said.get("hookEvent") or ""), command)]


def _message(entry: dict[str, Any]) -> dict[str, Any]:
    message = entry.get("message")
    return message if isinstance(message, dict) else {}


def _blocks(message: dict[str, Any]) -> list[dict[str, Any]]:
    content = message.get("content")
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _asked_in(entry: dict[str, Any]) -> dict[str, _Asked]:
    cwd = str(entry.get("cwd") or "")
    return {
        str(b.get("id")): _Asked(str(b.get("name") or ""), b["input"], cwd)
        for b in _blocks(_message(entry))
        if b.get("type") == "tool_use" and isinstance(b.get("input"), dict)
    }


def _backwards(path: str, end: int, at_most: int) -> list[bytes]:
    """The lines of the ``at_most`` bytes before ``end``, last first."""
    try:
        with open(path, "rb") as f:
            start = f.seek(max(0, end - at_most))
            return f.read(end - start).splitlines()[::-1]
    except OSError:
        return []
