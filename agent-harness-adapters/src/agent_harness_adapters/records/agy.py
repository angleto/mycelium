"""Antigravity's full transcript, read for what reached a reader
(docs/adr/0134, decision 6).

Seen in the transcripts of one machine, 17 to 26 December 2026: a text a hook
injects is an entry of type ``SYSTEM_MESSAGE`` from ``SYSTEM_SDK`` that wraps it
in words of agy's own, the same in 73 entries of 73, and names the hook's event
before it. An answer of the model is a ``PLANNER_RESPONSE`` with the calls it
asked, and the results that follow are ``GENERIC`` entries, in the order of the
calls and with no id. No compaction is recorded."""

from __future__ import annotations

from typing import Any

from agent_harness_adapters.delivery import Event, HostDelivery, Outcome, OutputKind
from agent_harness_adapters.records import Fact, News, Seen, Stepped, arrived, read_added

_HEAD = (
    "The following is a <SYSTEM_MESSAGE> not actually sent by the user. It is provided by the "
    "system as important information to pay attention to.\n\n<SYSTEM_MESSAGE>\n"
    "The following system message was injected by a "
)
_NAMED = " hook:\n"
_TAIL = "\n</SYSTEM_MESSAGE>"
_OUTPUT_OF = {
    "SessionStart": OutputKind.START_CONTEXT,
    "PreInvocation": OutputKind.STEP_CONTEXT,
}
_MARKS = (b'"SYSTEM_MESSAGE"', b'"PLANNER_RESPONSE"', b'"GENERIC"')


def news(event: Event, since: int | None, delivery: HostDelivery) -> News | None:
    if event.transcript is None:
        return None
    reading = _Reading(event, delivery)
    read_to = read_added(event.transcript, since, _MARKS, reading.tell)
    return None if read_to is None else News(read_to, tuple(reading.facts))


class _Reading:
    def __init__(self, event: Event, delivery: HostDelivery) -> None:
        self.facts: list[Fact] = []
        self._event, self._delivery = event, delivery
        self._asked: list[tuple[str, dict[str, Any]]] = []

    def tell(self, entry: dict[str, Any]) -> None:
        kind, content = entry.get("type"), entry.get("content")
        if kind == "SYSTEM_MESSAGE" and entry.get("source") == "SYSTEM_SDK":
            if isinstance(content, str) and (found := _unwrapped(content)) is not None:
                self.facts.append(arrived(*found))
        elif kind == "PLANNER_RESPONSE":
            self.facts.append(Stepped(str(entry.get("step_index"))))
            rows = entry.get("tool_calls")
            self._asked = [
                (str(r.get("name") or ""), r["args"])
                for r in (rows if isinstance(rows, list) else [])
                if isinstance(r, dict) and isinstance(r.get("args"), dict)
            ]
        elif kind == "GENERIC" and self._asked:
            tool, arguments = self._asked.pop(0)
            call = self._delivery.call(
                tool,
                None,
                arguments,
                _outcome(entry),
                scope=self._event.reader.agent or self._event.reader.session,
                cwd=self._event.cwd,
            )
            self.facts.append(Seen(call))


def _unwrapped(content: str) -> tuple[OutputKind | None, str] | None:
    if not content.startswith(_HEAD) or not content.endswith(_TAIL):
        return None
    name, found, text = content[len(_HEAD) : -len(_TAIL)].partition(_NAMED)
    return (_OUTPUT_OF.get(name), text) if found else None


def _outcome(entry: dict[str, Any]) -> Outcome:
    """Only a command says how it ended. An entry in error is a call that
    failed or one a hook refused, and only its words tell which."""
    code = entry.get("exit_code")
    if entry.get("status") == "DONE" and isinstance(code, int):
        return Outcome.OK if code == 0 else Outcome.FAILED
    return Outcome.UNKNOWN
