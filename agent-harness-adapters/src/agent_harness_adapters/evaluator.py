"""What a reader is told at an event, from a delivery bundle and from what the
reader was told before (docs/delivery-bundle.md, docs/adr/0134 decision 10).

This is that page as code, and nothing else: which text, in which words and in
how many strings. Which tags a file reveals, whether a string arrived and what a
host can carry are decided elsewhere. It imports nothing of the package, because
the server runs it too, for a session whose host has no hooks.

A step either happens whole or changes nothing: the record is written once,
after the last string is composed. Whoever keeps the record can therefore let an
error through and keep what it had."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from typing import Any, Final, NamedTuple

#: The schemas of a bundle this module reads. A kit refuses a release of any
#: other before it activates it.
SCHEMAS: Final = frozenset({4})

STARTED: Final = "started"
ASKED: Final = "asked"
_REFUSALS: Final = frozenset({"refuse_call", "refuse_end"})
_RESTARTS: Final = frozenset({"anew", "keep"})
_KIND_OF_LIST: Final = {"registers": "register", "facets": "facet", "stacks": "stack"}
_NAME: Final = re.compile(r"\{([^{}]*)\}")

Node = Mapping[str, Any]
Condition = Iterable[Iterable[str]]


class BundleError(ValueError):
    """The bundle is not one this module can read."""


class Refused(Exception):
    """The step names something the bundle does not have, or asks for a tag
    without the register it needs. Nothing of the record has changed."""


class Held(NamedTuple):
    """A unit as a reader has it. ``wording`` is equal for two texts that say
    the same."""

    name: str
    wording: str


class Said(NamedTuple):
    """One string, and what has to be undone if it never arrives."""

    output: str
    text: str
    #: The units it carries, as the reader has them once it arrives.
    units: Mapping[str, Held]
    #: What the reader had of each just before this string. At a start that
    #: empties the reader that is nothing, for every one of them: a string lost
    #: there gives back no wording the context has lost too.
    before: Mapping[str, Held | None]
    #: Units it names as no longer in force. The record has dropped them.
    forgotten: Mapping[str, Held]


class Bundle:
    """The bundle of a release, with its tags, units and texts by id."""

    __slots__ = (
        "events",
        "facets",
        "facts",
        "given",
        "groups",
        "joins",
        "messages",
        "place",
        "restarts",
        "tags",
        "texts",
        "units",
    )

    def __init__(self, data: Mapping[str, Any]) -> None:
        schema = data.get("schema")
        if schema not in SCHEMAS:
            raise BundleError(f"schema {schema!r}, and this reads {sorted(SCHEMAS)}")
        try:
            self.events: Mapping[str, Any] = data["events"]
            self.restarts: Mapping[str, str] = data["restarts"]
            self.given: Mapping[str, Any] = data["given"]
            #: The facts a caller may tell. One the evaluator works out is not
            #: among them, so that a step that names it is refused.
            self.facts = frozenset(data["facts"]["event"]) | frozenset(data["facts"]["given"])
            self.tags: dict[str, Node] = {tag["id"]: tag for tag in data["tags"]}
            self.facets: Sequence[Node] = data["facets"]
            self.groups: Sequence[Node] = data["groups"]
            #: In the order they are written, which is the order of the groups.
            self.units: dict[str, Node] = {
                unit["id"]: unit for group in self.groups for unit in group["units"]
            }
            #: Where each unit stands in that order.
            self.place = {unit: place for place, unit in enumerate(self.units)}
            self.texts: dict[str, Node] = {text["id"]: text for text in data["texts"]}
            self.messages: Sequence[Node] = data["messages"]
            self.joins: Mapping[str, str] = data["joins"]
        except (KeyError, TypeError) as error:
            raise BundleError(f"the bundle lacks something: {error!r}") from error
        unknown = set(self.restarts.values()) - _RESTARTS
        if unknown:
            raise BundleError(f"a start neither anew nor kept: {sorted(unknown)}")

    def tag(self, kind: str, name: str) -> str | None:
        """The id of the tag of this kind and name. An id is compared and never
        cut into pieces, so a name found in a file has to be looked up."""
        for tag in self.tags.values():
            if tag["kind"] == kind and tag["name"] == name:
                return str(tag["id"])
        return None


class Record:
    """What one reader carries, holds and is owed. It goes to JSON and back."""

    __slots__ = ("carries", "holds", "owed", "started")

    def __init__(
        self,
        carries: Iterable[str] = (),
        started: Iterable[str] = (),
        holds: Iterable[tuple[str, Held]] = (),
        owed: Iterable[str] = (),
    ) -> None:
        self.carries = frozenset(carries)
        #: Those of ``carries`` that some start brought: a restart leaves them.
        self.started = frozenset(started)
        #: In the order they came to be held.
        self.holds: dict[str, Held] = dict(holds)
        self.owed: list[str] = list(owed)

    def as_json(self) -> dict[str, Any]:
        return {
            "carries": sorted(self.carries),
            "started": sorted(self.started),
            # A list and not an object: the order is part of the record.
            "holds": [[unit, *held] for unit, held in self.holds.items()],
            "owed": self.owed,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Record:
        holds = ((unit, Held(name, wording)) for unit, name, wording in data["holds"])
        return cls(data["carries"], data["started"], holds, data["owed"])


def step(
    bundle: Bundle,
    record: Record,
    *,
    event: str,
    add: Collection[str] = (),
    facts: Collection[str] = (),
    given: Mapping[str, str] | None = None,
    size: Callable[[str], int] = len,
    room: int | None = None,
    strings: int = 1,
) -> list[Said]:
    """Tell the reader what this event brings, and write it down as held.

    ``room`` is the largest ``size`` one string may have, and ``strings`` how
    many may carry units; without a room there is one, of any length. A unit
    that is too long by itself is handed over all the same: whoever talks to the
    host deals with it."""
    told, arriving = frozenset(facts), frozenset(add)
    given = given or {}
    kept, anew = _admit(bundle, record, event, arriving, told, given)
    moment = _Moment(bundle, record, event, arriving, told, given, kept, anew)
    said = moment.say(size, room, strings)
    record.carries = moment.carries
    record.started = (record.started | arriving if event == STARTED else record.started) & (
        moment.carries
    )
    record.holds, record.owed = moment.holds, moment.owed
    return said


def give_back(record: Record, said: Said, units: Collection[str] | None = None) -> None:
    """This string never arrived. Its units, or only those named, go back to
    the head of what is owed, and the reader has of them what it had before.

    A unit the record holds in yet another wording is left alone: a later string
    has carried it. What the string named as no longer in force is held again,
    before the rest: it had been held for longer than what came since, and the
    order decides only in which order such names are listed."""
    lost = [
        unit
        for unit, held in said.units.items()
        if (units is None or unit in units) and record.holds.get(unit) == held
    ]
    for unit in lost:
        before = said.before[unit]
        if before is None:
            del record.holds[unit]
        else:
            record.holds[unit] = before
    record.owed = lost + [unit for unit in record.owed if unit not in lost]
    again = {unit: held for unit, held in said.forgotten.items() if unit not in record.holds}
    record.holds = again | record.holds


def rebase(bundle: Bundle, record: Record) -> list[str]:
    """Go on with another bundle: the tags it does not have are taken off, and
    returned. What it reworded or dropped needs nothing here, since the next
    step compares what is held with what the bundle says."""
    unknown = sorted(record.carries - bundle.tags.keys())
    record.carries = record.carries - frozenset(unknown)
    record.started &= record.carries
    return unknown


def select(bundle: Bundle, tags: Collection[str]) -> list[Said]:
    """Everything these tags bring to somebody who was told nothing."""
    return step(bundle, Record(), event=ASKED, add=tags)


def _met(condition: Condition, true: Collection[str]) -> bool:
    return any(all(name in true for name in names) for names in condition)


def _has_place(nodes: Iterable[Node]) -> bool:
    return any("units" in node for node in nodes)


def _admit(
    bundle: Bundle,
    record: Record,
    event: str,
    arriving: frozenset[str],
    told: frozenset[str],
    given: Mapping[str, str],
) -> tuple[frozenset[str], bool]:
    """Refuse the step, or say which tags stay and whether the reader starts
    anew."""
    if event not in bundle.events:
        raise Refused(f"no event {event!r}")
    for what, unknown in (
        ("tag", arriving - bundle.tags.keys()),
        ("fact", told - bundle.facts),
        ("string", given.keys() - bundle.given.keys()),
    ):
        if unknown:
            raise Refused(f"no {what} {', '.join(sorted(unknown))}")
    causes = sorted(told & bundle.restarts.keys())
    if len(causes) != (event == STARTED):
        raise Refused(f"{event!r} with the causes {causes}")
    anew = bool(causes) and bundle.restarts[causes[0]] == "anew"
    kept = record.carries & record.started if anew else record.carries
    for tag in sorted(arriving):
        needs = bundle.tags[tag]["needs_one_of"]
        if needs and (kept | arriving).isdisjoint(needs):
            raise Refused(f"{tag} needs one of {', '.join(needs)}")
    return kept, anew


class _Moment:
    """One step: what is the same for all of its strings, and the record as
    they change it. ``holds`` and ``owed`` are replaced and never altered in
    place, so a string can keep the ones it was composed against."""

    def __init__(
        self,
        bundle: Bundle,
        record: Record,
        event: str,
        arriving: frozenset[str],
        told: frozenset[str],
        given: Mapping[str, str],
        kept: frozenset[str],
        anew: bool,
    ) -> None:
        self.bundle = bundle
        self.event = event
        self.given = given
        self.carries = kept | arriving
        self.true = told | self.carries
        self.holds: dict[str, Held] = {} if anew else dict(record.holds)
        self.selected = frozenset(
            unit for unit, saying in bundle.units.items() if _met(saying["when"], self.carries)
        )
        # An ordered set: what is due, in the bundle's order.
        due = {
            unit: None for unit in bundle.units if unit in self.selected and not self._as_held(unit)
        }
        waiting = [] if anew else [unit for unit in record.owed if unit in due]
        for unit in waiting:
            del due[unit]
        joining = [unit for unit in due if event in bundle.units[unit]["on"]]
        self.owed = waiting + joining
        lacked = arriving - kept
        self.brought = [
            tag for name, tag in bundle.tags.items() if name in lacked and tag["kind"] != "register"
        ]
        self.gone = {unit: held for unit, held in self.holds.items() if unit not in self.selected}
        #: A unit the reader has in no wording joined what it is owed.
        self.gained = any(unit not in self.holds for unit in joining)

    def _as_held(self, unit: str) -> bool:
        held = self.holds.get(unit)
        return held is not None and held.wording == self.bundle.units[unit]["wording"]

    def say(self, size: Callable[[str], int], room: int | None, strings: int) -> list[Said]:
        chosen = self._choose()
        joined = [message for message in chosen if not message["alone"]]
        pieces: list[tuple[str, _Piece, int, int]] = []
        for message in chosen:
            if message["alone"]:
                pieces.append((message["output"], _Piece(self, [message["say"]], 0, False), 1, 1))
            elif message is joined[0]:
                made = self._divide(joined, size, room, strings)
                pieces += [
                    (message["output"], piece, part, len(made))
                    for part, piece in enumerate(made, 1)
                ]
        said = [piece.said(output, part, parts) for output, piece, part, parts in pieces]
        if any(string.forgotten for string in said):
            self.holds = {u: held for u, held in self.holds.items() if u not in self.gone}
        return [string for string in said if string.text]

    def _choose(self) -> list[Node]:
        true = set(self.true)
        true.update(
            name
            for name, things in (
                ("units", self.owed),
                ("brought", self.brought),
                ("gone", self.gone),
            )
            if things
        )
        heard = [
            message
            for message in self.bundle.messages
            if self.event in message["on"] and _met(message["if"], true)
        ]
        refusals = [message for message in heard if message["output"] in _REFUSALS]
        if refusals:
            return refusals[:1]
        # One string has the units, so one message has the place for them: the
        # first, and also when there is nothing to put in it.
        later = [message["id"] for message in heard if _has_place(message["say"])][1:]
        return [message for message in heard if message["id"] not in later]

    def _divide(
        self,
        joined: Sequence[Node],
        size: Callable[[str], int],
        room: int | None,
        strings: int,
    ) -> list[_Piece]:
        """The messages that share a string, as as many strings as they need
        and may have."""
        most = strings if room is not None else 1
        following: Sequence[Node] = next(
            (message["next"] for message in joined if _has_place(message["say"])), ()
        )
        sequences: list[Sequence[Node]] = [message["say"] for message in joined]
        made: list[_Piece] = []
        while sequences:
            another = bool(following) and len(made) + 1 < most
            piece = self._fill(sequences, another, size, room, most)
            made.append(piece)
            self.holds = self.holds | piece.units
            self.owed = [unit for unit in self.owed if unit not in piece.units]
            sequences = [following] if piece.followed else []
        return made

    def _fill(
        self,
        sequences: Sequence[Sequence[Node]],
        another: bool,
        size: Callable[[str], int],
        room: int | None,
        most: int,
    ) -> _Piece:
        """The string that takes the most units and still fits. Tried from the
        largest number down: the last unit takes with it the sentence that says
        more will come, so all of them may fit where all but one do not."""
        waiting = len(self.owed) if any(_has_place(nodes) for nodes in sequences) else 0
        for take in range(waiting, 1, -1):
            piece = _Piece(self, sequences, take, another and take < waiting)
            if room is None or size(piece.write(most, most)) <= room:
                return piece
        take = min(waiting, 1)
        return _Piece(self, sequences, take, another and take < waiting)


class _Piece:
    """One string: the sequences it says, the units it takes from the head of
    what is owed, and the record as it stands just before it."""

    def __init__(
        self, moment: _Moment, sequences: Sequence[Sequence[Node]], take: int, followed: bool
    ) -> None:
        bundle = moment.bundle
        self.moment = moment
        self.sequences = sequences
        self.followed = followed
        self.holds = moment.holds
        self.owed = frozenset(moment.owed)
        self.units = {
            unit: Held(bundle.units[unit]["name"], bundle.units[unit]["wording"])
            for unit in sorted(moment.owed[:take], key=bundle.place.__getitem__)
        }
        # A unit that is owed and held is held in another wording, or it would
        # not be owed.
        self.replaced = [bundle.units[unit] for unit in self.units if unit in self.holds]
        last = any(_has_place(nodes) for nodes in sequences) and not followed
        self.true = moment.true | self._worked_out(more=last and take < len(moment.owed))
        self.names_gone = False
        self.numbers = {"part": 1, "parts": 1}

    def _worked_out(self, *, more: bool) -> set[str]:
        moment = self.moment
        started = moment.event == STARTED
        units, brought = bool(self.units), bool(moment.brought)
        gone, replaced = bool(moment.gone), bool(self.replaced)
        gained = not started and moment.gained and not brought and not replaced
        steady = not (replaced or gained or gone)
        waited = not started and units and steady and not brought
        facts = {
            "units": units,
            "brought": brought,
            "gone": gone,
            "more": more,
            "replaced": replaced,
            "gained": gained,
            "steady": steady,
            "waited": waited,
        }
        return {name for name, true in facts.items() if true}

    def said(self, output: str, part: int, parts: int) -> Said:
        text = self.write(part, parts)
        return Said(
            output,
            text,
            self.units,
            {unit: self.holds.get(unit) for unit in self.units},
            self.moment.gone if self.names_gone else {},
        )

    def write(self, part: int, parts: int) -> str:
        self.numbers = {"part": part, "parts": parts}
        joins = self.moment.bundle.joins
        written = [(text, ends) for text, ends in map(self._sequence, self.sequences) if text]
        whole = joins["messages"].join(text for text, _ in written)
        return whole + joins["end"] if written and written[-1][1] else whole

    def _sequence(self, nodes: Iterable[Node], thing: Node | None = None) -> tuple[str, bool]:
        """What the nodes say, and whether its last words are units."""
        whole, ends = "", False
        for node in nodes:
            if "if" in node and not _met(node["if"], self.true):
                continue
            words = self._node(node, thing)
            if words:
                gap = node.get("gap", "") if whole else ""
                whole += gap + node.get("before", "") + words + node.get("after", "")
                ends = "units" in node and not node.get("after")
        return whole, ends

    def _node(self, node: Node, thing: Node | None) -> str:
        # First, because it has a `text` or an `own` beside it.
        if "each" in node:
            return self._each(node)
        if "text" in node:
            return self._text(node["text"], thing)
        if "given" in node:
            return self.moment.given.get(node["given"], "")
        if "units" in node:
            return self._units()
        if "number" in node:
            return str(self.numbers[node["number"]])
        if "own" in node and thing is not None:
            return str(thing[node["own"]])
        raise BundleError(f"a node that says nothing known: {sorted(node)}")

    def _text(self, name: str, thing: Node | None) -> str:
        text = self.moment.bundle.texts[name]
        variables = text["variables"]
        # In one pass: what is put in place of a name is not searched again.
        return _NAME.sub(
            lambda found: self._sequence(variables[found[1]], thing)[0], str(text["text"])
        )

    def _each(self, node: Node) -> str:
        things = self._list(node["each"])
        if not things:
            return str(node.get("none", ""))
        self.names_gone = self.names_gone or node["each"] == "gone"
        return str(node.get("join", "")).join(
            self._text(node["text"], thing) if "text" in node else str(thing[node["own"]])
            for thing in things
        )

    def _list(self, name: str) -> Sequence[Node]:
        moment = self.moment
        tags = moment.bundle.tags.values()
        if name in _KIND_OF_LIST:
            kind = _KIND_OF_LIST[name]
            return [tag for tag in tags if tag["kind"] == kind and tag["id"] in moment.carries]
        if name == "all_stacks":
            return [tag for tag in tags if tag["kind"] == "stack"]
        if name == "vocabulary":
            return [facet for facet in moment.bundle.facets if facet["register"] in moment.carries]
        if name == "brought":
            return moment.brought
        if name == "replaced":
            return self.replaced
        if name == "gone":
            return [{"name": held.name} for held in moment.gone.values()]
        raise BundleError(f"no list {name!r}")

    def _units(self) -> str:
        joins = self.moment.bundle.joins
        written = []
        for group in self.moment.bundle.groups:
            texts = [unit["text"] for unit in group["units"] if unit["id"] in self.units]
            if texts:
                written.append(self._head(group) + joins["head"] + group["separator"].join(texts))
        return joins["groups"].join(written)

    def _head(self, group: Node) -> str:
        """Chosen on the units of the group that are owed now, those that wait
        for a later string included."""
        members = [unit["id"] for unit in group["units"]]
        owed = [unit for unit in members if unit in self.owed]
        if any(unit in self.holds for unit in owed):
            which = "again"
        elif any(
            unit["id"] in self.holds
            for kin in self.moment.bundle.groups
            if kin["family"] == group["family"]
            for unit in kin["units"]
        ):
            which = "more"
        else:
            which = "first"
        thing = {
            "name": group["name"],
            "selected": sum(unit in self.moment.selected for unit in members),
            "total": len(members),
            "owed": len(owed),
        }
        return self._text(group["heads"][which], thing)
