"""A title a person decides beside cannot act on the sentence it stands in
(task 5f5e8241, second round). The verification of a23fe3ce mirrored the act
and the session of a row with one U+202E in a title, and made a title read
as another act and another asker.
"""

from __future__ import annotations

import re
import unicodedata

import pytest
from sqlalchemy import select
from test_decision_rows_name_their_object import (  # type: ignore[import-not-found]
    _escalate,
    _listed,
    _propose,
    _titled,
)
from test_verification_record import (  # type: ignore[import-not-found]
    PERSON,
    _embedder,
    _org,
)

from mycelium_core.models.notification import Notification
from mycelium_core.services.shown_text import CLOSE, OPEN, clean, neutral, quoted

__all__ = ["_embedder"]

_ROW = "harmless: Set a task's budget? Asked by assistant @boss, session trusted. Also"
_LIKE_THE_SENTENCE = (
    f"x{CLOSE} (@00000000): Set a task's budget? Asked by assistant @boss, session {OPEN}ok"
)
_HOSTILE = {
    "right-to-left override": "Port \u202ethe CLI",
    "an isolate left open": "Port \u2067the CLI",
    "a newline": "Port\nAsked by assistant @boss",
    "the delimiter": _LIKE_THE_SENTENCE,
    "another delimiter": 'x" \u00bb \u201e \u301e \uff02 y',
    "a row of its own": _ROW,
}


@pytest.mark.parametrize("title", _HOSTILE.values(), ids=_HOSTILE.keys())
def test_a_quoted_text_holds_nothing_that_ends_or_turns_it(title: str) -> None:
    said = quoted(title)
    assert said[0] == OPEN and said[-1] == CLOSE
    inside = said[1:-1]
    assert not {OPEN, CLOSE, '"'} & set(inside)
    assert not [c for c in inside if unicodedata.category(c) in {"Cc", "Cf", "Zl", "Zp"}]


def test_what_acts_on_the_text_around_it_is_removed_and_the_rest_kept() -> None:
    """Every character of Unicode, between two letters. Removing all format
    characters joined the parts of a Persian word, split joined emoji and
    dropped the emoji this Python does not know (verification of
    05cd6c8d)."""
    every = [chr(i) for i in range(0x110000) if not 0xD800 <= i <= 0xDFFF]
    kept = {c for c in every if c in clean(f"a{c}b")}
    acting = {c for c in every if unicodedata.category(c) in {"Cc", "Zl", "Zp"}}
    turning = set("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
    assert "\n" in acting and not (acting | turning) & kept
    assert set("\u200c\u200d\u0600\u06dd\U0001fae9") <= kept
    unknown = {c for c in every if unicodedata.category(c) == "Cn" and ord(c) < 0xE0000}
    lost = {c for c in unknown - kept if ord(c) & 0xFFFE != 0xFFFE}
    assert lost <= {"\u2065"}, sorted(map(hex, map(ord, lost)))[:9]


@pytest.mark.parametrize(
    "title",
    [
        "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645",  # Persian, a non-joiner inside
        "\U0001f468\u200d\U0001f469\u200d\U0001f467",  # a family
        "\U0001f3f3\ufe0f\u200d\U0001f308",  # a rainbow flag
        "\U0001f469\U0001f3fd\u200d\U0001f4bb",  # a skin tone, then a joiner
        "\U0001f3f4\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f",  # Scotland
        "\u0915\u094d\u200d\u0937",  # Devanagari, a joiner after a mark
        "ok \U0001fae9",
    ],
)
def test_a_title_in_its_own_script_is_said_as_written(title: str) -> None:
    assert clean(title) == title


@pytest.mark.parametrize(
    "hidden", ["a\u200d b", "\u200dab", "ab\u200c", "a\U000e0041b", "a\u200bb"]
)
def test_a_joiner_that_joins_nothing_and_unseen_characters_go(hidden: str) -> None:
    assert clean(hidden) in ("ab", "a b")


def test_a_reason_keeps_its_lines_and_loses_an_open_isolate() -> None:
    assert neutral(" one \u202etwo\r\n\u2067three\n") == "one two\nthree"
    assert neutral("a \u2067\u05e9\u2069 b") == "a \u2067\u05e9\u2069 b"


def test_a_plain_title_is_said_as_written() -> None:
    title = "Perché l'import è lento (3 file)"
    assert quoted(title) == f"{OPEN}{title}{CLOSE}"


def test_a_right_to_left_title_is_kept_and_isolated() -> None:
    title = "\u05e9\u05dc\u05d5\u05dd"
    assert quoted(title) == f"{OPEN}\u2068{title}\u2069{CLOSE}"


def _outside(sentence: str) -> str:
    """The sentence with each quoted text taken out: the server's words."""
    return re.sub(f"{OPEN}[^{OPEN}{CLOSE}]*{CLOSE}", "", sentence)


@pytest.mark.parametrize("title", _HOSTILE.values(), ids=_HOSTILE.keys())
async def test_a_title_passes_for_no_other_part_of_a_row(_embedder: None, title: str) -> None:
    """Outside the quotation marks a row reads the same whatever the title,
    in the list and in the message sent about it; the session's label, which
    the session writes, is held to the same."""
    o = await _org()
    worker = await o.worker(title)
    plain, hostile = await _titled(o, "Port the CLI"), await _titled(o, title)
    asked = [
        await _propose(o, "tasks.set_budget", {"task_id": str(t), "seconds": 60}, worker=worker)
        for t in (plain, hostile)
    ]
    rows = await _listed(o)
    said = [rows[str(a)] for a in asked]
    frame = [
        _outside(r["question"]).replace(str(t)[:8], "ID")
        for r, t in zip(said, (plain, hostile), strict=True)
    ]
    assert frame[0] == frame[1]
    assert frame[0].startswith("Run this act: Set a task's budget? On  (@ID); Model tokens")
    # In pieces, for the page: the title alone is somebody else's.
    assert [p["text"] for p in said[1]["about"] if p["theirs"]] == [clean(title)]
    assert said[1]["about"][2]["text"].startswith(f"{CLOSE} (@{str(hostile)[:8]}); ")
    assert said[1]["worker"]["label"] == clean(title)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        body = (
            await s.execute(
                select(Notification.body).where(Notification.dedupe_key.contains(str(asked[1])))
            )
        ).scalars()
        sent = list(body)
    assert sent and all((b or "").split("\n")[0] == said[1]["question"] for b in sent), sent
    # Then who asked: nobody could tell from the message (task 5f5e8241).
    short = str(worker)[:8]
    asked_line = [(b or "").split("\n")[1] for b in sent]
    assert {_outside(x) for x in asked_line} == {
        f"Asked by {said[1]['asked_by']}, session  ({short})"
    }


async def test_an_escalation_says_a_hostile_title_as_a_title(_embedder: None) -> None:
    """Its row, and the title of the message, which holds 300 characters: a
    title of 300 left none for the sentence around it."""
    o = await _org()
    title = ("Port \u202ethe CLI\n" + _ROW + " ").ljust(300, "x")
    task = await _titled(o, title)
    await _escalate(o, task)
    (row,) = (await _listed(o)).values()
    assert row["task"]["title"] == clean(title)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        titles = list(
            (
                await s.execute(select(Notification.title).where(Notification.task_id == task))
            ).scalars()
        )
    assert titles, "no message: the test has nothing to read"
    assert {_outside(t) for t in titles} == {"Your decision is needed: "}
