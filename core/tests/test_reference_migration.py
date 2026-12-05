"""The rewrite of old references into the ``@`` form (task 17013870), decided
on bodies alone: the resolver here is a dictionary, so every case says what
the workspace holds and what the body becomes."""

from __future__ import annotations

import uuid

import pytest

from mycelium_core.services.reference_extract import Reference
from mycelium_core.services.reference_migration import (
    Edit,
    Resolved,
    Target,
    move_anchor,
    plan_body,
)

TASK = uuid.UUID("7d101690-bd5d-421f-8251-401b1e1ac401")
NOTE = uuid.UUID("91cf6aaa-0000-4000-8000-000000000001")
TWIN_A = uuid.UUID("abcd1234-0000-4000-8000-00000000000a")
TWIN_B = uuid.UUID("abcd1234-0000-4000-8000-00000000000b")
TAG = uuid.UUID("c0ffee12-0000-4000-8000-000000000002")

ENTITIES: list[Target] = [
    ("task", TASK),
    ("note", NOTE),
    ("task", TWIN_A),
    ("note", TWIN_B),
    ("tag", TAG),
]


async def resolve(ref: Reference) -> Resolved | None:
    """The projection's terms, over ENTITIES: tasks and notes by prefix for
    every syntax but a typed one; a mention by id and kind; a bare code that
    names nothing is not a reference, a chip or an ``@`` that names nothing
    is dangling."""
    code = ref.token.split(":", 1)[-1].replace("-", "")
    if ref.syntax == "mention":
        hit = [(k, i) for k, i in ENTITIES if str(i) == ref.token and k == ref.mention_kind]
    else:
        kinds = {ref.mention_kind} if ref.mention_kind else {"task", "note"}
        hit = [(k, i) for k, i in ENTITIES if k in kinds and i.hex.startswith(code)]
    if len(hit) == 1:
        return Resolved("resolved", hit[0])
    if len(hit) > 1:
        return Resolved("ambiguous", None)
    return None if ref.syntax == "bare" else Resolved("dangling", None)


async def test_a_chip_a_bare_code_and_a_mention_become_at_references() -> None:
    body = f"vedi `7d101690`, poi 91cf6aaa e [la nota](@note:{NOTE}).\n"
    plan = await plan_body(body, resolve)
    assert plan.new_body == f"vedi @7d101690, poi @91cf6aaa e @{NOTE}.\n"
    assert [e.syntax for e in plan.edits] == ["chip", "bare", "mention"]
    assert plan.lost == set()
    assert plan.named_after == {("task", TASK), ("note", NOTE)}


async def test_the_code_is_kept_as_written_a_full_uuid_and_its_case_included() -> None:
    plan = await plan_body(f"`{str(TASK).upper()}` e 7D101690\n", resolve)
    assert plan.new_body == f"@{str(TASK).upper()} e @7D101690\n"


async def test_a_code_the_at_form_cannot_carry_is_written_as_the_full_id() -> None:
    # A chip may hold 4 to 36 characters; ``@`` needs 8 hex digits and whole
    # groups.
    plan = await plan_body("`7d1016` e `7d101690-bd`\n", resolve)
    assert plan.new_body == f"@{TASK} e @{TASK}\n"


async def test_what_names_nothing_is_not_touched() -> None:
    body = "commit `deadbeef`, hash 0badc0de, colore `#ffc800`\n"
    plan = await plan_body(body, resolve)
    assert not plan.changed
    assert plan.edits == [] and plan.skips == []


async def test_code_blocks_inline_code_urls_and_link_targets_are_not_touched() -> None:
    body = (
        "```\n7d101690\n```\n\n"
        "    91cf6aaa indented\n\n"
        "`echo 7d101690` https://x.test/7d101690 [l](https://x.test/91cf6aaa)\n"
    )
    plan = await plan_body(body, resolve)
    assert not plan.changed


async def test_an_ambiguous_code_is_listed_unless_a_person_chose() -> None:
    plan = await plan_body("vedi `abcd1234`\n", resolve)
    assert not plan.changed
    assert [(s.old, s.reason) for s in plan.skips] == [("`abcd1234`", "ambiguous")]
    chosen = await plan_body(
        "vedi `abcd1234`\n", resolve, known={("chip", "abcd1234", 0): ("note", TWIN_B)}
    )
    assert chosen.new_body == f"vedi @{TWIN_B}\n"
    assert chosen.lost == set()


async def test_where_an_at_would_not_read_as_a_reference_the_old_form_stays() -> None:
    # After a slash or a dot the ``@`` is an address, not a reference; in a
    # link label nothing is read as ``@``.
    body = "path/7d101690 e v1.91cf6aaa e [`7d101690`](https://x.test)\n"
    plan = await plan_body(body, resolve)
    assert not plan.changed
    assert {s.reason for s in plan.skips} == {"context"}
    assert len(plan.skips) == 3
    assert plan.lost == set()


async def test_a_mention_of_a_tag_keeps_its_type() -> None:
    plan = await plan_body(f"[design](@tag:{TAG})\n", resolve)
    assert plan.new_body == f"@tag:{TAG}\n"


async def test_line_endings_and_everything_around_the_codes_are_kept() -> None:
    body = "| a | b |\r\n| --- | --- |\r\n| `7d101690` | **91cf6aaa** |\r\n"
    plan = await plan_body(body, resolve)
    assert plan.new_body == "| a | b |\r\n| --- | --- |\r\n| @7d101690 | **@91cf6aaa** |\r\n"
    assert plan.edits[0].old == "`7d101690`"
    assert body[plan.edits[0].start : plan.edits[0].end] == "`7d101690`"


async def test_rewriting_twice_changes_nothing_the_second_time() -> None:
    first = await plan_body(f"`7d101690` 91cf6aaa [n](@note:{NOTE}) `7d1016`\n", resolve)
    second = await plan_body(first.new_body, resolve)
    assert first.changed and not second.changed


@pytest.mark.parametrize("body", ["", "testo senza codici\n"])
async def test_a_body_with_nothing_to_do_is_left_alone(body: str) -> None:
    plan = await plan_body(body, resolve)
    assert not plan.changed and plan.edits == []


async def test_an_occurrence_whose_recorded_target_is_gone_stays_as_text() -> None:
    # The projection recorded a task that no longer exists: its ``@`` form
    # would name nothing.
    gone = uuid.UUID("0b0b0b0b-0000-4000-8000-000000000009")
    plan = await plan_body(
        "vedi 0b0b0b0b\n", resolve, known={("bare", "0b0b0b0b", 0): ("task", gone)}
    )
    assert not plan.changed
    assert [(s.old, s.reason) for s in plan.skips] == [("0b0b0b0b", "gone")]
    assert plan.lost == set()


async def _edits(body: str) -> list[Edit]:
    return (await plan_body(body, resolve)).edits


async def test_an_anchor_on_a_rewritten_code_moves_with_it() -> None:
    body = "prima `7d101690` dopo\n"
    mv = move_anchor(
        body,
        await _edits(body),
        {"anchor_quote": "`7d101690`", "anchor_prefix": "prima ", "anchor_suffix": " dopo"},
    )
    assert (mv.effect, mv.fields) == ("rewritten", {"anchor_quote": "@7d101690"})


async def test_a_suggestion_moves_its_original_text_with_its_quote() -> None:
    body = "x `7d101690` y\n"
    mv = move_anchor(
        body,
        await _edits(body),
        {"anchor_quote": "x `7d101690`", "original_text": "x `7d101690`"},
    )
    assert mv.fields == {"anchor_quote": "x @7d101690", "original_text": "x @7d101690"}


async def test_a_code_in_the_prefix_moves_the_prefix() -> None:
    body = "vedi 7d101690 e poi questo\n"
    mv = move_anchor(
        body,
        await _edits(body),
        {"anchor_quote": "questo", "anchor_prefix": "vedi 7d101690 e poi "},
    )
    assert mv.fields == {"anchor_prefix": "vedi @7d101690 e poi "}


@pytest.mark.parametrize(
    "anchor",
    [
        {"anchor_quote": "prima `7d10"},  # takes half the chip
        {"anchor_quote": "1690` dopo"},
        {"anchor_quote": "dopo", "anchor_prefix": "690` "},  # the prefix starts inside it
    ],
)
async def test_an_anchor_that_takes_part_of_a_code_is_cut(anchor: dict[str, str]) -> None:
    body = "prima `7d101690` dopo\n"
    assert move_anchor(body, await _edits(body), anchor).effect == "cut"


async def test_an_anchor_away_from_the_codes_is_untouched_and_a_lost_one_unlocated() -> None:
    body = "prima `7d101690` dopo, fine\n"
    edits = await _edits(body)
    assert move_anchor(body, edits, {"anchor_quote": "fine"}).effect == "untouched"
    assert move_anchor(body, edits, {"anchor_quote": "assente"}).effect == "unlocated"
    assert move_anchor(body, edits, {"anchor_quote": None}).effect == "untouched"
