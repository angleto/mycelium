"""What delivering needs of a host, in one vocabulary (docs/adr/0134): the
events, the outputs that answer them, and what each host says it can do.

Observing (``vocabulary.HookEvent``) asks what a session is doing. This asks
what may be put in front of its model, and when. Three things hold on every
host:

- an event names its **reader**, the session or one subagent in it. Two
  readers share a session and never a context;
- an event says what it can be **answered** with there and then
  (``Event.carries``), which is not the same on every host: agy cannot add a
  text after a tool, and hands it over at the next step;
- what the host does not say is ``unknown`` or None, never a guess.

Nothing here decides which text, when, or whether it arrived."""

from __future__ import annotations

import enum
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

from agent_harness_adapters.files import NOTHING, Touched
from agent_harness_adapters.vocabulary import DeliveryCapability, HostCapability

# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------


class EventKind(enum.StrEnum):
    """The six events (decision 2), for adapters and for drivers."""

    STARTED = "started"
    PROMPTED = "prompted"
    CALL_ASKED = "call_asked"
    CALLS_SETTLED = "calls_settled"
    #: The one the model raises on purpose: no hook fires for it, the adapter
    #: finds the kit's own command among the settled calls.
    ASKED = "asked"
    ENDING = "ending"


class StartCause(enum.StrEnum):
    """Why a reader starts. ``StartSource`` is the server's list of the same
    thing, which has no fork and calls a compaction ``compact``."""

    STARTUP = "startup"
    RESUME = "resume"
    CLEAR = "clear"
    COMPACTION = "compaction"
    FORK = "fork"


class Outcome(enum.StrEnum):
    OK = "ok"
    FAILED = "failed"
    REFUSED = "refused"
    #: The host does not tell. On Claude Code that is every call of a batch.
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Reader:
    """Whose context an event is about."""

    #: The host's id of the root session.
    session: str
    #: The subagent's id. None: the session itself.
    agent: str | None = None
    #: The host's name for the subagent's kind, where it gives one. Claude
    #: Code ends a subagent's compaction with a ``SubagentStop`` that has
    #: none: an end is refused only to a reader that was seen to start.
    agent_type: str | None = None


@dataclass(frozen=True)
class Call:
    """One tool call: asked, or settled."""

    #: The host's own name of the tool.
    tool: str
    call_id: str | None
    arguments: Mapping[str, Any]
    outcome: Outcome = Outcome.UNKNOWN
    #: How the adapter finds the files; read through :attr:`files`.
    find_files: Callable[[], Touched] | None = field(default=None, repr=False, compare=False)
    keep_before: Callable[[], None] | None = field(default=None, repr=False, compare=False)

    @cached_property
    def files(self) -> Touched:
        """The files the call touched, found the first time they are read:
        listing a tree costs a git process, and most calls can bring their
        reader nothing it does not have."""
        return self.find_files() if self.find_files is not None else NOTHING

    def remember(self) -> None:
        """Of a call asked, before it runs: keep where it starts and what the
        tree is like, for the process that will see it settled. Nothing for a
        tool whose arguments name its files."""
        if self.keep_before is not None:
            self.keep_before()


@dataclass(frozen=True, slots=True)
class Event:
    kind: EventKind
    host: str
    #: The host's own name of the event, which its answer has to repeat.
    host_event: str
    reader: Reader
    cwd: str
    #: What this very event can be answered with. Empty: nothing now, and
    #: what it brings goes with a later one.
    carries: frozenset[OutputKind] = frozenset()
    #: A text handed over here is gone from the context when the turn ends.
    passing: bool = False
    #: The reader's own record, where the host names one.
    transcript: str | None = None
    #: ``started``. None: the host gave no reason, or one outside the five.
    cause: StartCause | None = None
    #: ``prompted``: what the person wrote. ``ending``: the reader's last
    #: answer. Never written down.
    said: str | None = None
    #: ``call_asked``: the call. ``calls_settled``: those of the step, or
    #: none where the host has told them one by one before it.
    calls: tuple[Call, ...] = ()
    #: ``asked``: the parts of its work the model named.
    facets: tuple[str, ...] = ()
    stacks: tuple[str, ...] = ()
    #: ``ending``: this end was already refused in this turn.
    already_refused: bool = False


# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------


class OutputKind(enum.StrEnum):
    """The four outputs (decision 3)."""

    START_CONTEXT = "start_context"
    STEP_CONTEXT = "step_context"
    REFUSE_CALL = "refuse_call"
    REFUSE_END = "refuse_end"


#: The capability that says a host can produce each output. The outputs are
#: what a deliverer does and the capabilities what a session has or lacks,
#: which is why two of them read the other way round; this table is the one
#: place that says they are the same thing.
CAPABILITY_OF: Mapping[OutputKind, HostCapability | DeliveryCapability] = {
    OutputKind.START_CONTEXT: HostCapability.CONTEXT_INJECTION,
    OutputKind.STEP_CONTEXT: DeliveryCapability.STEP_CONTEXT,
    OutputKind.REFUSE_CALL: DeliveryCapability.CALL_REFUSAL,
    OutputKind.REFUSE_END: DeliveryCapability.END_REFUSAL,
}


@dataclass(frozen=True, slots=True)
class Output:
    kind: OutputKind
    #: Whole, as its receipt will be compared.
    text: str


class OutputError(ValueError):
    """An answer the host would not take as it is meant: of a kind this event
    does not carry, twice of one kind, or longer than the host leaves whole."""


def told(delivery: HostDelivery, event: Event, outputs: Sequence[Output]) -> dict[OutputKind, str]:
    """The texts of one answer by kind, once they are such that the host will
    take them as they are meant; :class:`OutputError` when they are not. A
    process gives one text of each kind, so two of one kind are a mistake
    here, and joining them would make a text no receipt would match."""
    texts: dict[OutputKind, str] = {}
    for output in outputs:
        if output.kind not in event.carries:
            raise OutputError(f"{event.host} takes no {output.kind} at {event.host_event}")
        if output.kind in texts:
            raise OutputError(f"two texts of {output.kind} for one {event.host_event}")
        if not output.text.strip():
            raise OutputError(f"an empty {output.kind}")
        limit = delivery.outputs[output.kind].limit
        if limit is not None and not limit.holds(output.text):
            raise OutputError(
                f"{output.kind} of {limit.size(output.text)} {limit.unit}, "
                f"and {event.host} leaves {limit.amount} whole"
            )
        texts[output.kind] = output.text
    return texts


class Unit(enum.StrEnum):
    CHARACTERS = "characters"
    #: As Codex estimates them: four bytes of UTF-8 each.
    TOKENS = "tokens"


class CountedOn(enum.StrEnum):
    """What a limit is counted on: never on an event as a whole, on the hosts
    known so far, so several entries for one event multiply it."""

    #: Each text a hook gives.
    TEXT = "text"
    #: Each message a hook entry gives, with a limit the entry may set.
    ENTRY = "entry"


class Over(enum.StrEnum):
    """What becomes of a text over the limit."""

    #: Its head stays, with the name of a file nobody is asked to read.
    PREVIEW = "preview"


@dataclass(frozen=True, slots=True)
class Limit:
    amount: int
    unit: Unit
    counted_on: CountedOn
    over: Over

    def size(self, text: str) -> int:
        if self.unit is Unit.TOKENS:
            return (len(text.encode("utf-8", "surrogatepass")) + 3) // 4
        return len(text)

    def holds(self, text: str) -> bool:
        return self.size(text) <= self.amount


class Receipt(enum.StrEnum):
    """How it is known that a text reached the reader (decision 6)."""

    #: The host writes it in the reader's record: ``news`` finds it there.
    RECORD = "record"
    #: A refusal is its own: the call did not run, or the turn went on.
    ITSELF = "itself"
    #: It cannot be known. A text sent stays sent.
    NONE = "none"


@dataclass(frozen=True, slots=True)
class TextRule:
    #: None: none is known, which is not a promise that there is none.
    limit: Limit | None
    receipt: Receipt


@dataclass(frozen=True, slots=True)
class HostEvent:
    """One of the host's own events: what it is here, and what it can be
    answered with."""

    kinds: tuple[EventKind, ...]
    carries: frozenset[OutputKind] = frozenset()
    #: What it carries lasts for the turn only.
    passing: bool = False


@dataclass(frozen=True, slots=True)
class HostDelivery:
    """What one host produces, declared as data by its adapter."""

    #: By the host's own name of the event.
    events: Mapping[str, HostEvent]
    outputs: Mapping[OutputKind, TextRule]
    #: The causes of a start the host tells.
    causes: frozenset[StartCause]
    #: Whether every event of a subagent names it.
    subagents: bool

    def __post_init__(self) -> None:
        carried = {o for e in self.events.values() for o in e.carries}
        if carried != set(self.outputs):
            odd = ", ".join(sorted(carried ^ set(self.outputs)))
            raise ValueError(f"declared in one of events and outputs and not in the other: {odd}")

    def host_events(self, kind: EventKind) -> tuple[str, ...]:
        """The host's events that give ``kind``; empty: it does not know it."""
        if kind is EventKind.ASKED:
            kind = EventKind.CALLS_SETTLED
        return tuple(name for name, e in self.events.items() if kind in e.kinds)

    def declared(self) -> list[str]:
        """The delivery capabilities the host has, as the hub is told them."""
        has = {CAPABILITY_OF[o] for o in self.outputs}
        if self.subagents:
            has.add(DeliveryCapability.SUBAGENT_EVENTS)
        if self.outputs and all(r.receipt is not Receipt.NONE for r in self.outputs.values()):
            has.add(DeliveryCapability.DELIVERY_RECEIPT)
        return [c.value for c in DeliveryCapability if c in has]

    def lacking(self) -> list[str]:
        """Those it has not: said, never left to be guessed from silence."""
        has = self.declared()
        return [c.value for c in DeliveryCapability if c.value not in has]


# ---------------------------------------------------------------------------
# Drivers
# ---------------------------------------------------------------------------

#: The events of a driver (docs/adr/0121, decision 2 of the amendment of
#: 2026-12-22, and docs/adr/0134, decision 9) that are events here, by the
#: name that list gives them. The rest of the list (a permission or a question
#: asked, a plan, usage, errors, the end of the session) is about the person
#: or the service and starts no delivery. A driver has none of the outputs, so
#: its events carry nothing: a turn it says has ended is not one it can hold.
DRIVER_EVENTS: Mapping[str, EventKind] = {
    "session known": EventKind.STARTED,
    "turn begun": EventKind.PROMPTED,
    "call asked": EventKind.CALL_ASKED,
    "calls settled": EventKind.CALLS_SETTLED,
    "turn ended": EventKind.ENDING,
}
