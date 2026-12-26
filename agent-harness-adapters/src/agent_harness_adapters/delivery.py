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

Nothing here decides which text, when, or whether it arrived.

No dataclass here or in what a hook loads: the module they come from costs 22 ms
of processor to import, at every tool call of every session."""

from __future__ import annotations

import enum
import json
from collections.abc import Callable, Collection, Mapping, Sequence
from functools import partial
from typing import Any, NamedTuple

from agent_harness_adapters.files import NOTHING, Kept, Touched, named, of_patch, shell_call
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


class ToolKind(enum.StrEnum):
    """What a tool is for, whatever its host calls it."""

    SHELL = "shell"
    READ = "read"
    WRITE = "write"
    #: It hands work to another agent.
    DELEGATE = "delegate"
    #: Any other, one of the person's own servers included.
    OTHER = "other"


class HostTool(NamedTuple):
    """One of the host's own tools: what it is for, and which of its arguments
    says what it touches."""

    kind: ToolKind
    #: For the shell the command, for a file tool the path. None: it has none.
    argument: str | None = None
    #: The argument is a patch, whose lines name its files.
    patch: bool = False


class Reader(NamedTuple):
    """Whose context an event is about."""

    #: The host's id of the root session.
    session: str
    #: The subagent's id. None: the session itself.
    agent: str | None = None
    #: The host's name for the subagent's kind, where it gives one. Claude
    #: Code ends a subagent's compaction with a ``SubagentStop`` that has
    #: none: an end is refused only to a reader that was seen to start.
    agent_type: str | None = None


class Call:
    """One tool call: asked, or settled."""

    __slots__ = (
        "_files",
        "_find_files",
        "_keep_before",
        "arguments",
        "call_id",
        "command",
        "kind",
        "outcome",
        "tool",
    )

    def __init__(
        self,
        tool: str,
        kind: ToolKind,
        call_id: str | None,
        arguments: Mapping[str, Any],
        outcome: Outcome = Outcome.UNKNOWN,
        *,
        command: str | None = None,
        find_files: Callable[[], Touched] | None = None,
        keep_before: Callable[[], None] | None = None,
    ) -> None:
        #: The host's own name of the tool.
        self.tool = tool
        self.kind = kind
        self.call_id = call_id
        self.arguments = arguments
        self.outcome = outcome
        #: Of a shell call: the command, whatever the host calls its argument.
        self.command = command
        self._find_files = find_files
        self._keep_before = keep_before
        self._files: Touched | None = None

    #: Equal by value, like the events it is in, and like them with a mapping
    #: inside: not to be used as a key.
    __hash__ = None  # type: ignore[assignment]

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Call):
            return NotImplemented
        mine = (self.tool, self.call_id, self.arguments, self.outcome)
        return mine == (other.tool, other.call_id, other.arguments, other.outcome)

    def __repr__(self) -> str:
        return f"Call({self.tool!r}, {self.kind}, {self.call_id!r}, {self.outcome})"

    @property
    def files(self) -> Touched:
        """The files the call touched, found the first time they are read:
        listing a tree costs a git process, and most calls can bring their
        reader nothing it does not have."""
        if self._files is None:
            self._files = self._find_files() if self._find_files is not None else NOTHING
        return self._files

    def remember(self) -> None:
        """Of a call asked, before it runs: keep where it starts and what the
        tree is like, for the process that will see it settled. Nothing for a
        tool whose arguments name its files."""
        if self._keep_before is not None:
            self._keep_before()


class Event(NamedTuple):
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
    registers: tuple[str, ...] = ()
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


class Output(NamedTuple):
    kind: OutputKind
    #: Whole, as its receipt will be compared.
    text: str


class OutputError(ValueError):
    """An answer the host would not take as it is meant: of a kind this event
    does not carry, twice of one kind, or longer than the host leaves whole."""


def with_asked(event: Event) -> tuple[Event, ...]:
    """The event and, when one of the calls that settled ran the kit's own
    command, what it asked for: two events of one reader at one moment."""
    commands = [c.command for c in event.calls if c.command is not None]
    if event.kind is not EventKind.CALLS_SETTLED or not commands:
        return (event,)
    # Deferred import: only a step with a shell command can hold the kit's.
    from agent_harness_adapters import kit

    named = kit.asked(commands)
    if named is None:
        return (event,)
    ask = event._replace(
        kind=EventKind.ASKED,
        calls=(),
        registers=named.registers,
        facets=named.facets,
        stacks=named.stacks,
    )
    return event, ask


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


class Limit(NamedTuple):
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


class TextRule(NamedTuple):
    #: None: none is known, which is not a promise that there is none.
    limit: Limit | None
    receipt: Receipt


class HostEvent(NamedTuple):
    """One of the host's own events: what it is here, and what it can be
    answered with."""

    kinds: tuple[EventKind, ...]
    carries: frozenset[OutputKind] = frozenset()
    #: What it carries lasts for the turn only.
    passing: bool = False


class StartCopies(NamedTuple):
    """How many times the command that empties the queue is registered for one
    start: a text has a limit and a start has several. Beside them a session
    has the copy that opens it. What does not fit goes with the next event."""

    session: int = 1
    subagent: int = 1


class HostDelivery:
    """What one host produces, declared as data by its adapter."""

    __slots__ = ("causes", "events", "outputs", "start_copies", "subagents", "tools")

    def __init__(
        self,
        *,
        events: Mapping[str, HostEvent],
        outputs: Mapping[OutputKind, TextRule],
        tools: Mapping[str, HostTool],
        causes: frozenset[StartCause],
        subagents: bool,
        start_copies: StartCopies | None = None,
    ) -> None:
        #: By the host's own name of the event.
        self.events = events
        self.outputs = outputs
        #: By the host's own name of the tool: those that are not ``other``.
        self.tools = tools
        #: The causes of a start the host tells.
        self.causes = causes
        #: Whether every event of a subagent names it.
        self.subagents = subagents
        self.start_copies = start_copies or StartCopies()
        carried = {o for e in events.values() for o in e.carries}
        if carried != set(outputs):
            odd = ", ".join(sorted(carried ^ set(outputs)))
            raise ValueError(f"declared in one of events and outputs and not in the other: {odd}")

    def call(
        self,
        tool: str,
        call_id: str | None,
        given: Any,
        outcome: Outcome = Outcome.UNKNOWN,
        *,
        scope: str,
        cwd: str,
        keep: Kept | None = None,
    ) -> Call:
        """A call as the host tells it, with the way to its files: from a
        payload and from the reader's record alike, so that one found only
        there does not pass for one that touched nothing.

        ``scope`` is where the call's id is unique. A host that gives none has
        its calls told apart by what they were asked with."""
        kind, name, patch = self.tools.get(tool, HostTool(ToolKind.OTHER))
        arguments = given if isinstance(given, dict) else {}
        value = arguments.get(name) if name is not None else None
        find: Callable[[], Touched] | None = None
        before: Callable[[], None] | None = None
        if kind is ToolKind.SHELL:
            key = call_id or json.dumps(arguments, sort_keys=True, default=str)
            find, before = shell_call(value, cwd, f"{scope}/{key}", keep)
        elif name is not None:
            find = partial(of_patch if patch else named, value, cwd, written=kind is ToolKind.WRITE)
        return Call(
            tool,
            kind,
            call_id,
            arguments,
            outcome,
            command=value if kind is ToolKind.SHELL and isinstance(value, str) else None,
            find_files=find,
            keep_before=before,
        )

    def copies(self, reader: Reader) -> int:
        """How many processes empty the queue at a start of this reader, as
        hooks installed today register them."""
        return self.start_copies.session if reader.agent is None else self.start_copies.subagent

    def tools_of(self, kinds: Collection[ToolKind]) -> tuple[str, ...]:
        """The host's names of the tools of these kinds, for a matcher.
        ``other`` has none to give: a matcher for it would name every tool."""
        return tuple(name for name, tool in self.tools.items() if tool.kind in kinds)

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
