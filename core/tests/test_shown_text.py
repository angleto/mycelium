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
from mycelium_core.services.shown_text import CLOSE, OPEN, clean, quoted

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


def test_every_format_and_control_character_is_neutralised() -> None:
    every = [chr(i) for i in range(0x110000) if not 0xD800 <= i <= 0xDFFF]
    acting = [c for c in every if unicodedata.category(c) in {"Cc", "Cf", "Zl", "Zp"}]
    assert "\u202e" in acting and "\n" in acting
    assert [hex(ord(c)) for c in acting if clean(f"a{c}b") not in ("ab", "a b")] == []


def test_a_plain_title_is_said_as_written() -> None:
    assert (
        quoted("Perché l'import è lento (3 file)")
        == f"{OPEN}Perché l'import è lento (3 file){CLOSE}"
    )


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
    assert frame[0] == frame[1] == "Run this act: Set a task's budget? On  (@ID)"
    assert said[1]["about"] == f"{quoted(title)} (@{str(hostile)[:8]})"
    assert said[1]["worker"]["label"] == clean(title)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        body = (
            await s.execute(
                select(Notification.body).where(Notification.dedupe_key.contains(str(asked[1])))
            )
        ).scalars()
        sent = list(body)
    assert sent and all((b or "").split("\n")[0] == said[1]["question"] for b in sent), sent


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
