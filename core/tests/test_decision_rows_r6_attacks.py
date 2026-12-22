"""Attacks of the check of round 6 of task 5f5e8241 on its two fixes.

Observed failing on 1bb58385 with both fixes taken out of person_acts (the
time counted compared only for a closed entry closed by the correction, and
no owner named), 2026-12-22: 26 of 35, every open-timer case and every case
naming an owner, in both languages (then 26 of 35 with a null handle
skipped; that case is gone, the store refuses a null handle).

What a correction of a timer says it will count, against what confirming it
stores, through the proposal, the person's page and the confirmation; and
who a budget names as the one the task goes back to.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from test_acts_do_what_they_say import (  # type: ignore[import-not-found]
    _Case,
    _version,
)
from test_decision_rows_name_their_object import (  # type: ignore[import-not-found]
    _propose,
    _titled,
)
from test_verification_record import (  # type: ignore[import-not-found]
    _embedder,
    _org,
)

__all__ = ["_embedder"]

_COUNTED = {"en": "Time counted", "it": "Tempo contato"}
_RUNNING = {"en": "and running", "it": "e in corso"}


def _told(row: str, lang: str) -> str:
    return row.partition(f"{_COUNTED[lang]}: ")[2]


def _hms(seconds: int) -> str:
    return str(dt.timedelta(seconds=seconds))


async def _case(lang: str) -> tuple[_Case, sa.Engine, uuid.UUID]:
    o = await _org()
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    case = _Case(o, "time.entry.update", engine, lang)
    case.write("UPDATE users SET language = :l WHERE id = :u", l=lang, u=o.user)
    seed = await _titled(o, "seed")
    return case, engine, seed


def _member(c: _Case, handle: str | None) -> uuid.UUID:
    member = uuid.uuid4()
    c.write(
        "INSERT INTO users (id, email, password_hash, handle) VALUES (:u, :e, 'x', :h)",
        u=member,
        e=f"{uuid.uuid4().hex[:8]}@example.test",
        h=handle,
    )
    c.write(
        "INSERT INTO memberships (org_id, user_id, role) VALUES (:o, :u, 'member')",
        o=c.o.org,
        u=member,
    )
    return member


# Each: the entry's columns relative to now, the correction, and whether it
# is left running. Hours.
_TIMERS: dict[str, dict[str, Any]] = {
    # banked an hour, paused, resumed 30 minutes ago; closed 4 h after start
    "paused_then_resumed": {
        "start": -5,
        "banked": 3600,
        "resumed": -0.5,
        "end": -1,
        "was": 5400,
        "will": 4 * 3600,
    },
    # several pauses banked 1:30, paused now; closed 7 h after start
    "several_pauses_paused": {
        "start": -8,
        "banked": 5400,
        "resumed": None,
        "end": -1,
        "was": 5400,
        "will": 7 * 3600,
    },
    # running from its start two hours ago, never paused; closed after one hour
    "still_running": {
        "start": -2,
        "banked": 0,
        "resumed": -2,
        "end": -1,
        "was": 7200,
        "will": 3600,
    },
}


@pytest.mark.parametrize("lang", ["en", "it"])
@pytest.mark.parametrize("name", sorted(_TIMERS))
@pytest.mark.parametrize("whose", ["mine", "another_members"])
async def test_closing_a_timer_says_what_it_bills(
    name: str, lang: str, whose: str, _embedder: None
) -> None:
    t = _TIMERS[name]
    case, engine, seed = await _case(lang)
    try:
        entry = case.make("time_entries", seed)
        now = dt.datetime.now(dt.UTC).replace(microsecond=0)
        start = now + dt.timedelta(hours=t["start"])
        resumed = None if t["resumed"] is None else now + dt.timedelta(hours=t["resumed"])
        case.write(
            "UPDATE time_entries SET started_at = :s, ended_at = NULL, duration_seconds = NULL, "
            "accumulated_seconds = :b, resumed_at = :r, billable = true WHERE id = :e",
            s=start,
            b=t["banked"],
            r=resumed,
            e=entry,
        )
        if whose == "another_members":
            other = _member(case, f"m-{uuid.uuid4().hex[:6]}")
            case.write("UPDATE time_entries SET user_id = :u WHERE id = :e", u=other, e=entry)
        end = now + dt.timedelta(hours=t["end"])
        row, page = await case.run(
            entry_id=str(entry),
            expected_version=_version(case, "time_entries", entry),
            ended_at=end.isoformat(),
        )
        billed = case.one("SELECT duration_seconds FROM time_entries WHERE id = :e", e=entry)
    finally:
        engine.dispose()
    assert billed == t["will"], (billed, row)
    told = _told(row, lang)
    # was: the running segment ticks between the setup and the read.
    was = _hms(t["was"])[:-1]
    expected = {"en": f"{_hms(billed)} (it was {was}", "it": f"{_hms(billed)} (era {was}"}[lang]
    assert told.startswith(expected), row
    assert page["counted_time"].startswith(expected), page


@pytest.mark.parametrize("lang", ["en", "it"])
async def test_correcting_the_start_of_a_paused_timer_says_it_runs_again(
    lang: str, _embedder: None
) -> None:
    case, engine, seed = await _case(lang)
    try:
        entry = case.make("time_entries", seed)
        now = dt.datetime.now(dt.UTC).replace(microsecond=0)
        case.write(
            "UPDATE time_entries SET started_at = :s, ended_at = NULL, duration_seconds = NULL, "
            "accumulated_seconds = 3600, resumed_at = NULL WHERE id = :e",
            s=now - dt.timedelta(hours=3),
            e=entry,
        )
        start = now - dt.timedelta(hours=2)
        row, _ = await case.run(
            entry_id=str(entry),
            expected_version=_version(case, "time_entries", entry),
            started_at=start.isoformat(),
        )
        stored = case.one(
            "SELECT accumulated_seconds, resumed_at, ended_at FROM time_entries WHERE id = :e",
            e=entry,
        )
    finally:
        engine.dispose()
    assert tuple(stored) == (0, start, None)
    told = _told(row, lang)
    assert re.match(rf"2:00:0\d {re.escape(_RUNNING[lang])} \(", told), row
    assert "1:00:00" in told, row


@pytest.mark.parametrize("lang", ["en", "it"])
async def test_correcting_the_start_of_a_closed_paused_entry(lang: str, _embedder: None) -> None:
    case, engine, seed = await _case(lang)
    try:
        entry = case.make("time_entries", seed)
        case.write(
            "UPDATE time_entries SET started_at = '2026-12-01T10:00:00Z', "
            "ended_at = '2026-12-01T12:00:00Z', duration_seconds = 3600, "
            "accumulated_seconds = 3600, resumed_at = NULL WHERE id = :e",
            e=entry,
        )
        row, _ = await case.run(
            entry_id=str(entry),
            expected_version=_version(case, "time_entries", entry),
            started_at="2026-12-01T09:00:00Z",
        )
        billed = case.one("SELECT duration_seconds FROM time_entries WHERE id = :e", e=entry)
    finally:
        engine.dispose()
    assert billed == 3 * 3600
    told = _told(row, lang)
    assert told.startswith({"en": "3:00:00 (it was 1:00:00)", "it": "3:00:00 (era 1:00:00)"}[lang])


# ----- the budget ---------------------------------------------------------------

_YOU = {"en": "before it comes back to you", "it": "prima che torni a te"}
_UNNAMED = {"en": "whoever owns it", "it": "chi lo possiede"}


async def _budget_row(
    lang: str, handle: str | None, *, owner_is_reader: bool, **budget: Any
) -> str:
    case, engine, seed = await _case(lang)
    case.op_id = "tasks.set_budget"
    try:
        if not owner_is_reader:
            member = _member(case, handle)
            case.write("UPDATE tasks SET owner_id = :u WHERE id = :t", u=member, t=seed)
        row, _ = await case.run(task_id=str(seed), **budget)
    finally:
        engine.dispose()
    return row


@pytest.mark.parametrize("lang", ["en", "it"])
@pytest.mark.parametrize(
    "budget", [{"tokens": 10}, {"credits": "1.5"}, {"seconds": 30}], ids=lambda b: next(iter(b))
)
async def test_the_owner_reads_back_to_you(
    lang: str, budget: dict[str, Any], _embedder: None
) -> None:
    row = await _budget_row(lang, None, owner_is_reader=True, **budget)
    assert _YOU[lang] in row, row


@pytest.mark.parametrize("lang", ["en", "it"])
@pytest.mark.parametrize(
    "budget", [{"tokens": 10}, {"credits": "1.5"}, {"seconds": 30}], ids=lambda b: next(iter(b))
)
async def test_another_owner_is_named(lang: str, budget: dict[str, Any], _embedder: None) -> None:
    handle = f"ow.n-er_{uuid.uuid4().hex[:6]}"
    row = await _budget_row(lang, handle, owner_is_reader=False, **budget)
    assert f"@{handle}" in row and _YOU[lang] not in row, row


# A null handle is refused by the store (NOT NULL), so it is not a case.
@pytest.mark.parametrize("handle", ["evil <b>x</b>", "a@b", "x\u202ey", "with space", ""], ids=repr)
async def test_an_odd_handle_is_not_drawn(handle: str, _embedder: None) -> None:
    if handle:
        handle = f"{handle}{uuid.uuid4().hex[:6]}"
    row = await _budget_row("en", handle, owner_is_reader=False, tokens=10)
    assert _UNNAMED["en"] in row and _YOU["en"] not in row, row
    if handle:
        assert handle not in row, row


async def test_a_task_the_reader_cannot_read(_embedder: None) -> None:
    """A budget proposed on another workspace's task is written down; its row
    names neither that task nor its owner."""
    o, other = await _org(), await _org()
    theirs = await _titled(other, "theirs")
    asked = await _propose(o, "tasks.set_budget", {"task_id": str(theirs), "tokens": 5})
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    try:
        case = _Case(o, "tasks.set_budget", engine, "en")
        shown = await case.person("decisions.show", {"decision_id": str(asked)})
        with engine.connect() as conn:
            handle = conn.execute(
                sa.text(
                    "SELECT u.handle FROM tasks t JOIN users u ON u.id = t.owner_id WHERE t.id = :t"
                ),
                {"t": theirs},
            ).scalar()
    finally:
        engine.dispose()
    said = str(shown)
    assert "“theirs”" not in said, said
    assert _UNNAMED["en"] in said, said
    assert handle and f"@{handle}" not in said, said
