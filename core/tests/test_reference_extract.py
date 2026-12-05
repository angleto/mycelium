"""What counts as a written reference (ADR-0073 decision 2), without a DB.

The corpus is shared with the web suite
(``web/src/lib/markdownSource/bodyReferences.agreement.test.ts``): this side
must produce exactly the listed references, the web side the chips and
mentions among them.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pytest

from mycelium_core.services.reference_extract import extract_references

_CORPUS = Path(__file__).resolve().parents[2] / "web/src/shared/fixtures/body_references.json"


def _cases() -> list[dict[str, Any]]:
    return list(json.loads(_CORPUS.read_text(encoding="utf-8"))["cases"])


def _as_rows(body: str) -> list[list[Any]]:
    return [
        [r.syntax, r.token, r.ordinal] + ([r.mention_kind] if r.syntax == "mention" else [])
        for r in extract_references(body)
    ]


@pytest.mark.parametrize("case", _cases(), ids=lambda c: c["name"])
def test_corpus(case: dict[str, Any]) -> None:
    assert _as_rows(case["body"]) == case["expected"]


def test_corpus_covers_every_syntax() -> None:
    syntaxes = {row[0] for case in _cases() for row in case["expected"]}
    assert syntaxes == {"at", "mention", "chip", "bare"}


@pytest.mark.parametrize("case", _cases(), ids=lambda c: c["name"])
def test_extraction_is_idempotent(case: dict[str, Any]) -> None:
    assert extract_references(case["body"]) == extract_references(case["body"])


def test_offsets_delimit_the_written_form() -> None:
    uid = "9cf6bc7f-1111-2222-3333-444455556666"
    body = f"A `91cf6aaa` B [label](@note:{uid}) C 91cf6aaa."
    spans = [body[r.start : r.end] for r in extract_references(body)]
    assert spans == ["`91cf6aaa`", f"[label](@note:{uid})", "91cf6aaa"]


def test_anchor_is_the_rendered_sentence() -> None:
    uid = "9cf6bc7f-1111-2222-3333-444455556666"
    body = f"First sentence. We cite [**the duct**](@note:{uid}) here. Last one."
    (ref,) = extract_references(body)
    assert ref.anchor is not None
    assert ref.anchor.exact == "the duct"
    assert ref.anchor.prefix == "We cite "
    assert ref.anchor.suffix == " here."


def test_anchor_stays_inside_its_block() -> None:
    body = "# Heading text\n\n`91cf6aaa` opens this paragraph.\n\n- next block"
    (ref,) = extract_references(body)
    assert ref.anchor is not None
    assert ref.anchor.prefix == ""
    assert ref.anchor.suffix == " opens this paragraph."


def test_editing_around_a_reference_keeps_its_identity() -> None:
    before = extract_references("x `91cf6aaa` y `91cf6aaa`")
    after = extract_references("new text first. x `91cf6aaa` y changed `91cf6aaa` z")
    assert [(r.syntax, r.token, r.ordinal) for r in before] == [
        (r.syntax, r.token, r.ordinal) for r in after
    ]


def test_at_offsets_include_the_sign() -> None:
    body = "Fatto (@task:91cf6aaa), poi @abcd1234."
    spans = [body[r.start : r.end] for r in extract_references(body)]
    assert spans == ["@task:91cf6aaa", "@abcd1234"]


def test_typed_at_carries_its_kind() -> None:
    (ref,) = extract_references("See @note:91cf6aaa.")
    assert (ref.syntax, ref.token, ref.mention_kind) == ("at", "note:91cf6aaa", "note")


# Offsets are where the written form is in the body, whatever block it sits
# in. markdown-it takes a block's markers off each line of its content (the
# ``> `` of a quote, the indentation of a list item's continuation lines),
# so an offset recovered from the content alone lands a few characters off
# on every line but the first: the migration of task 17013870 found 86 such
# occurrences in production, which its read-back check refused to rewrite.
@pytest.mark.parametrize(
    ("body", "written"),
    [
        ("1. primo rigo\n   il contenuto della scheda `86c6a1c5`. Fine\n", "`86c6a1c5`"),
        ("riga uno\n   seconda 3276b266 qui\n", "3276b266"),
        ("> uno\n> due `86c6a1c5`\n", "`86c6a1c5`"),
        ("- a\n  - b\n    c 3276b266\n", "3276b266"),
        ("- a\n  b [n](@note:91cf6aaa-0000-4000-8000-000000000001)\n", None),
        ("a &amp; b &#35; 3276b266\n", "3276b266"),
        ("a\\*b\\_ @91cf6aaa\n", "@91cf6aaa"),
        ("riga  \n   dopo un a capo 3276b266\n", "3276b266"),
    ],
)
def test_offsets_hold_on_every_line_of_a_block(body: str, written: str | None) -> None:
    (ref,) = extract_references(body)
    expected = written or "[n](@note:91cf6aaa-0000-4000-8000-000000000001)"
    assert body[ref.start : ref.end] == expected


def test_two_cells_with_the_same_text_have_their_own_offsets() -> None:
    body = "| a | b |\n| --- | --- |\n| `86c6a1c5` | `86c6a1c5` |\n"
    refs = extract_references(body)
    assert [body[r.start : r.end] for r in refs] == ["`86c6a1c5`", "`86c6a1c5`"]
    assert refs[0].start != refs[1].start


def test_offsets_hold_on_generated_bodies() -> None:
    """Every construct mixed with every other: the written form of each
    reference is what its offsets cut out of the body."""
    rng = random.Random(17013870)  # noqa: S311 -- a seeded sample of bodies, not a secret
    atoms = ["parola", "**forte**", "`86c6a1c5`", "3276b266", "[l](https://x.test)"]
    atoms += ["&amp;", "\\*", "`codice x`", "@7d101690", "é→", "a&b"]

    def line() -> str:
        return " ".join(rng.choice(atoms) for _ in range(rng.randint(1, 5)))

    shapes = [
        lambda: line() + "\n   " + line(),
        lambda: "- " + line() + "\n  " + line() + "\n- " + line(),
        lambda: "1. " + line() + "\n   " + line(),
        lambda: "> " + line() + "\n> " + line() + "\n" + line(),
        lambda: "- a\n  - " + line() + "\n    " + line(),
        lambda: "| a | b |\n| --- | --- |\n| " + line() + " | " + line() + " |",
        lambda: line() + "\n" + line() + "\n---",
    ]
    form = {
        "chip": lambda w, t: w.lower() == f"`{t}`",
        "bare": lambda w, t: w.lower() == t,
        "at": lambda w, t: w.lower() == f"@{t}",
        "mention": lambda w, t: w.startswith("[") and w.endswith(")"),
    }
    for _ in range(400):
        body = "\n\n".join(rng.choice(shapes)() for _ in range(rng.randint(1, 4))) + "\n"
        for r in extract_references(body):
            assert form[r.syntax](body[r.start : r.end], r.token), (r, body)
