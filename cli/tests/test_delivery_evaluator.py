"""The evaluator says what docs/delivery-bundle.md says (docs/adr/0134 decision
10), and what it wrote down can be undone when a string never arrives.

The cases are the example's own: the builder that packs true releases wrote
their answers. What no case shows has a test of its own below, on a copy of the
example with one thing changed."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

import agent_harness_adapters
from agent_harness_adapters.evaluator import (
    Bundle,
    BundleError,
    Held,
    Record,
    Refused,
    Said,
    give_back,
    rebase,
    select,
    step,
)

EXAMPLE = Path(__file__).resolve().parents[2] / "core/tests/invented_methods/out"
DATA: dict[str, Any] = json.loads((EXAMPLE / "bundle.json").read_text(encoding="utf-8"))
CASES: list[dict[str, Any]] = [
    json.loads(line) for line in (EXAMPLE / "cases.jsonl").read_text(encoding="utf-8").splitlines()
]
GIVEN = ("event", "add", "facts", "given", "room", "strings")
FIRST, SECOND = "BKR-01", "BKR-02"
START: dict[str, Any] = {"event": "started", "facts": ["session", "startup"]}
COMPACTED: dict[str, Any] = {"event": "started", "facts": ["session", "compaction"]}


def changed(edit: Callable[[dict[str, Any]], None]) -> Bundle:
    data = copy.deepcopy(DATA)
    edit(data)
    return Bundle(data)


def each_unit(data: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    return (unit for group in data["groups"] for unit in group["units"])


def reword(data: dict[str, Any], name: str = FIRST) -> None:
    for unit in each_unit(data):
        if unit["id"] == name:
            unit["text"], unit["wording"] = unit["text"] + " Twice.", "0" * 12


def drop(*names: str) -> Callable[[dict[str, Any]], None]:
    def edit(data: dict[str, Any]) -> None:
        for group in data["groups"]:
            group["units"] = [unit for unit in group["units"] if unit["id"] not in names]

    return edit


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def answer(bundle: Bundle, record: Record, asked: Mapping[str, Any]) -> list[Said] | None:
    for held in asked.get("holds", ()):
        record.holds[held["id"]] = Held(held["name"], held["wording"])
    try:
        return step(bundle, record, **{key: asked[key] for key in GIVEN if key in asked})
    except Refused:
        return None


@pytest.fixture(scope="module")
def bundle() -> Bundle:
    return Bundle(DATA)


@pytest.mark.parametrize(
    "case", CASES, ids=[f"{line}-{case['kind']}" for line, case in enumerate(CASES, 1)]
)
def test_a_case_is_answered_as_it_says(bundle: Bundle, case: dict[str, Any]) -> None:
    if "every" in case:
        (only,) = case["steps"]
        lines = hashlib.sha256()
        for number in range(2 ** len(case["every"])):
            more = [tag for place, tag in enumerate(case["every"]) if number >> place & 1]
            said = answer(bundle, Record(), {**only, "add": [*only["add"], *more]})
            assert said is not None and len(said) <= 1
            lines.update((digest(said[0].text) if said else "").encode() + b"\n")
        assert lines.hexdigest() == case["sha256"]
        return
    record = Record()
    for asked in case["steps"]:
        said = answer(bundle, record, asked)
        if asked.get("refused"):
            assert said is None
        else:
            assert said is not None
            have = [(s.output, len(s.text), digest(s.text), s.text) for s in said]
            assert have == [
                (w["output"], w["chars"], w["sha256"], w["text"]) for w in asked["said"]
            ]
        # The engine writes the record down between two events.
        record = Record.from_json(json.loads(json.dumps(record.as_json())))


def test_a_unit_said_again_keeps_its_place(bundle: Bundle) -> None:
    """The one sentence of the page that no case shows."""
    record = Record()
    (said,) = step(bundle, record, event="asked", add=["register:bakery"])
    assert list(record.holds) == list(said.units) == [FIRST, SECOND]

    (said,) = step(changed(reword), record, event="asked")
    assert "Twice." in said.text and list(said.units) == [FIRST]

    without = changed(drop(FIRST, SECOND))
    (said,) = step(without, record, event="calls_settled")
    assert f"{FIRST}, {SECOND} was struck out." in said.text
    assert list(said.forgotten) == [FIRST, SECOND]
    assert step(without, record, event="calls_settled") == []


@pytest.mark.parametrize(
    ("asked", "why"),
    [
        ({"event": "noon"}, "no event 'noon'"),
        ({"event": "asked", "add": ["register:sea"]}, "no tag register:sea"),
        ({"event": "asked", "facts": ["units"]}, "no fact units"),
        ({"event": "asked", "given": {"salt": "x"}}, "no string salt"),
        ({"event": "started", "facts": ["session"]}, "with the causes"),
        ({"event": "started", "facts": ["clear", "resume"]}, "with the causes"),
        ({"event": "asked", "facts": ["clear"]}, "with the causes"),
        ({"event": "asked", "add": ["facet:pond"]}, "facet:pond needs one of register:garden"),
    ],
)
def test_a_step_that_is_refused_changes_nothing(
    bundle: Bundle, asked: dict[str, Any], why: str
) -> None:
    record = Record()
    step(bundle, record, **START, add=["register:bakery"], room=1)
    before = json.dumps(record.as_json())
    with pytest.raises(Refused, match=why):
        step(bundle, record, **asked)
    assert json.dumps(record.as_json()) == before


def test_a_step_that_breaks_changes_nothing() -> None:
    def unknown_node(data: dict[str, Any]) -> None:
        for message in data["messages"]:
            if message["id"] == "answer":
                message["say"].append({"rhyme": "moon"})

    record = Record()
    before = json.dumps(record.as_json())
    with pytest.raises(BundleError, match="rhyme"):
        step(changed(unknown_node), record, event="asked", add=["register:bakery"])
    assert json.dumps(record.as_json()) == before


# --- a string that never arrived


def test_a_lost_string_is_owed_again_and_said_the_same(bundle: Bundle) -> None:
    record = Record()
    said = step(bundle, record, **START, add=["register:bakery", "facet:oven"], room=1, strings=2)
    first, second = (string for string in said if string.units)
    for lost in (second, first):
        give_back(record, lost)
    assert record.holds == {}
    assert record.owed[:2] == [*first.units, *second.units]
    again = step(bundle, record, event="calls_settled", room=1)
    assert [list(string.units) for string in again] == [list(first.units)]


def test_a_lost_rewording_leaves_the_wording_held_before(bundle: Bundle) -> None:
    """Or the reader would be counted as holding words it never read."""
    record = Record()
    step(bundle, record, event="asked", add=["register:bakery"])
    old = record.holds[FIRST]
    new = changed(reword)
    (said,) = step(new, record, event="asked")
    assert said.before == {FIRST: old} and record.holds[FIRST] != old
    give_back(record, said)
    assert record.holds[FIRST] == old and list(record.holds) == [FIRST, SECOND]
    (again,) = step(new, record, event="asked")
    assert again.text == said.text


@pytest.mark.parametrize("cause", ["compaction", "clear"])
def test_a_start_that_empties_the_reader_gives_back_nothing_held(
    bundle: Bundle, cause: str
) -> None:
    """The context lost the words from before the start too. A string of the
    start that is lost must not bring them back into the record: the units would
    count as held and never be said again."""
    record = Record()
    step(bundle, record, **START, add=["register:bakery"])
    step(changed(reword), record, event="calls_settled")
    said = step(bundle, record, event="started", facts=["session", cause])
    assert [set(string.before.values()) for string in said if string.units] == [{None}]
    for string in said:
        give_back(record, string)
    assert record.holds == {} and record.owed == [FIRST, SECOND]


def test_a_reader_that_resumes_keeps_what_it_held(bundle: Bundle) -> None:
    record = Record()
    step(bundle, record, **START, add=["register:bakery"])
    held = dict(record.holds)
    assert step(bundle, record, event="started", facts=["session", "resume"]) == []
    assert record.holds == held


def test_only_the_units_named_go_back(bundle: Bundle) -> None:
    record = Record()
    (said,) = step(bundle, record, event="asked", add=["register:bakery"])
    give_back(record, said, [SECOND])
    assert list(record.holds) == [FIRST] and record.owed == [SECOND]


def test_a_unit_said_again_since_is_not_taken_back(bundle: Bundle) -> None:
    record = Record()
    (old,) = step(bundle, record, event="asked", add=["register:bakery"])
    (new,) = step(changed(reword), record, event="asked")
    give_back(record, old)
    assert record.holds == {FIRST: new.units[FIRST]} and record.owed == [SECOND]


def test_what_was_struck_out_is_struck_out_again(bundle: Bundle) -> None:
    record = Record()
    step(bundle, record, event="asked", add=["register:bakery"])
    without = changed(drop(FIRST))
    (said,) = step(without, record, event="calls_settled")
    assert list(record.holds) == [SECOND]
    give_back(record, said)
    assert list(record.holds) == [FIRST, SECOND]
    (again,) = step(without, record, event="calls_settled")
    assert again.text == said.text


# --- another bundle, a new reader


def test_a_tag_the_new_bundle_lacks_is_taken_off(bundle: Bundle) -> None:
    def without_clay(data: dict[str, Any]) -> None:
        data["tags"] = [tag for tag in data["tags"] if tag["id"] != "stack:clay"]
        data["groups"] = [group for group in data["groups"] if group["id"] != "stack:clay"]

    record = Record()
    step(bundle, record, **START, add=["register:bakery", "stack:clay"])
    new = changed(without_clay)
    assert rebase(new, record) == ["stack:clay"]
    assert record.carries == record.started == {"register:bakery"}
    assert rebase(new, record) == []


def test_what_is_owed_and_no_longer_there_is_let_go(bundle: Bundle) -> None:
    record = Record(["register:bakery"], owed=[SECOND, FIRST])
    (said,) = step(changed(drop(SECOND)), record, event="asked")
    assert list(said.units) == [FIRST] and record.owed == []


def test_everything_some_tags_bring(bundle: Bundle) -> None:
    (said,) = select(bundle, ["register:garden", "facet:pond"])
    assert said.output == "step_context" and list(said.units) == ["GDN-01"]
    with pytest.raises(Refused):
        select(bundle, ["facet:pond"])


def test_a_tag_is_found_by_its_kind_and_name(bundle: Bundle) -> None:
    assert bundle.tag("stack", "clay") == "stack:clay"
    assert bundle.tag("facet", "clay") is None


# --- what the page says and the example does not use


def test_the_room_is_measured_as_the_host_measures(bundle: Bundle) -> None:
    def in_bytes(text: str) -> int:
        return len(text.encode()) * 10

    whole = select(bundle, ["register:bakery"])[0].text
    asked: dict[str, Any] = {"event": "asked", "add": ["register:bakery"], "room": len(whole)}
    assert len(step(bundle, Record(), **asked)[0].units) == 2
    assert len(step(bundle, Record(), **asked, size=in_bytes)[0].units) == 1


def test_a_text_put_in_braces_is_not_searched_again() -> None:
    def say_braces(data: dict[str, Any]) -> None:
        for message in data["messages"]:
            if message["id"] == "bell":
                message["say"] = [{"text": "outer"}]
        data["texts"] += [
            {
                "id": "outer",
                "on": [],
                "text": "{a} {b}",
                "variables": {"a": [{"given": "side"}], "b": [{"given": "reason"}]},
            },
        ]

    (said,) = step(
        changed(say_braces),
        Record(["register:bakery"]),
        event="prompted",
        facts=["hurry"],
        given={"side": "{b}", "reason": "rain"},
    )
    assert said.text == "{b} rain"


def test_a_refusal_with_a_place_takes_the_units_and_the_first_is_the_only_one() -> None:
    def two_refusals(data: dict[str, Any]) -> None:
        for message in data["messages"]:
            if message["id"] == "crumbs":
                message["if"] = [["register:bakery"]]

    record = Record(["register:bakery"])
    said = step(changed(two_refusals), record, event="ending", facts=["leaving"])
    assert [string.output for string in said] == ["refuse_end"]
    assert not said[0].units


@pytest.mark.parametrize(
    ("edit", "why"),
    [
        (lambda data: data.update(schema=5), "schema 5"),
        (lambda data: data.pop("joins"), "joins"),
        (lambda data: data["restarts"].update(resume="perhaps"), "perhaps"),
    ],
)
def test_a_bundle_of_another_form_is_not_read(
    edit: Callable[[dict[str, Any]], None], why: str
) -> None:
    with pytest.raises(BundleError, match=why):
        changed(edit)


# --- what it costs to have


def test_it_loads_nothing_of_the_package_and_nothing_slow() -> None:
    """The server runs it with no adapter, and a hook at every tool call."""
    source = Path(agent_harness_adapters.__file__).parent / "evaluator.py"
    code = (
        "import importlib.util, json, sys; before = set(sys.modules);"
        f"spec = importlib.util.spec_from_file_location('evaluator', {str(source)!r});"
        "spec.loader.exec_module(importlib.util.module_from_spec(spec));"
        "print(json.dumps(sorted(set(sys.modules) - before)))"
    )
    run = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60, check=True
    )
    loaded = set(json.loads(run.stdout))
    assert not {name for name in loaded if name.startswith("agent_harness_adapters")}
    assert not loaded & {"dataclasses", "inspect", "subprocess", "hashlib", "pathlib", "logging"}
