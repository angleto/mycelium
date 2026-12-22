"""What a time correction bills is what the person read (task 7b159e99).

Its row states a rate and whether the entry is billed, which are its
client's: nothing the act touches, so the state of its objects does not see
them change. Read, changed, confirmed: refused with what changed, nothing
written, and the current terms on the next reading.

Observed failing on 51a3b41b, 2026-12-22: 8 of 8, five of them because the
act ran, the entry billed at 60 after the person read 40. The other three
read what did not exist there (the terms, the comparison); the one on the
hold was also seen failing with ``hold`` left out of
``person_acts._refuse_other_terms``.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError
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

from mycelium_core.errors import ConflictError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import person_acts

__all__ = ["_embedder"]


class _Entry:
    """An entry stored at 100 EUR whose client's rate is 40, and the request
    to correct it."""

    def __init__(self, case: _Case, entry: uuid.UUID) -> None:
        self.case, self.entry = case, entry
        self.asked = ""

    def client(self, **columns: Any) -> None:
        for name, value in columns.items():
            self.case.write(
                f"UPDATE client_profile SET {name} = :v WHERE org_id = :o",  # noqa: S608 (this file's names)
                v=value,
                o=self.case.o.org,
            )

    def stored(self) -> tuple[str, bool, int]:
        row = self.case.one(
            "SELECT rate_snapshot::text, billable, version FROM time_entries WHERE id = :e",
            e=self.entry,
        )
        return tuple(row)

    async def propose(self, **change: Any) -> None:
        version = _version(self.case, "time_entries", self.entry)
        params = {"entry_id": str(self.entry), "expected_version": version, **change}
        self.asked = str(await _propose(self.case.o, "time.entry.update", params))

    async def read(self) -> dict[str, Any]:
        shown: dict[str, Any] = await self.case.person(
            "decisions.show", {"decision_id": self.asked}
        )
        return shown

    async def confirm(self, shown: dict[str, Any], **over: Any) -> dict[str, Any]:
        option = next(x for x in shown["options"] if x["act"])
        body = {
            "decision_id": self.asked,
            "digest": shown["digest"],
            "key": option["key"],
            "terms": option["act"]["terms"],
            **over,
        }
        done: dict[str, Any] = await self.case.person("decisions.answer", body)
        return done


def _row(shown: dict[str, Any]) -> str:
    return "".join(p["text"] for p in shown["about"])


@pytest_asyncio.fixture
async def e(_embedder: None) -> AsyncIterator[_Entry]:
    o = await _org()
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    try:
        case = _Case(o, "time.entry.update", engine, "en")
        entry = _Entry(case, case.make("time_entries", await _titled(o, "seed")))
        case.write(
            "UPDATE time_entries SET rate_snapshot = 100, billable = true WHERE id = :e",
            e=entry.entry,
        )
        entry.client(hourly_rate=40)
        yield entry
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("lang", "said"),
    [
        ("en", "Hourly rate: 60.00 EUR (it was 40.00 EUR)"),
        ("it", "Tariffa oraria: 60.00 EUR (era 40.00 EUR)"),
    ],
)
async def test_a_rate_changed_since_it_was_read_is_refused(e: _Entry, lang: str, said: str) -> None:
    e.case.write("UPDATE users SET language = :l WHERE id = :u", l=lang, u=e.case.o.user)
    await e.propose(billable=True)
    shown = await e.read()
    assert "40.00 EUR" in _row(shown)
    before = e.stored()
    e.client(hourly_rate=60)
    with pytest.raises(ConflictError) as refused:
        await e.confirm(shown)
    assert refused.value.code is MessageCode.DECISION_TERMS_CHANGED
    assert refused.value.params["changes"] == said
    assert e.stored() == before

    again = await e.read()
    assert again["status"] == "open"
    assert "60.00 EUR" in _row(again) and "40.00 EUR" not in _row(again)
    assert (await e.confirm(again))["status"] == "answered"
    assert e.stored()[:2] == ("60.00", True)


async def test_billing_changed_since_it_was_read_is_refused(e: _Entry) -> None:
    """Moved to a task that follows its client: billed when read, not billed
    when confirmed, and the other way round, where the rate had never been
    said."""
    task = await _titled(e.case.o, "Another task")
    await e.propose(task_id=str(task))
    shown = await e.read()
    assert "to be billed, as for that task" in _row(shown)
    e.client(default_billable=False)
    with pytest.raises(ConflictError) as refused:
        await e.confirm(shown)
    assert refused.value.params["changes"] == "Billing: not to be billed (it was to be billed)"

    shown = await e.read()
    assert "not to be billed" in _row(shown) and "EUR" not in _row(shown)
    e.client(default_billable=True)
    with pytest.raises(ConflictError) as refused:
        await e.confirm(shown)
    assert refused.value.params["changes"] == (
        "Billing: to be billed (it was not to be billed); Hourly rate: 40.00 EUR"
    )
    await e.confirm(await e.read())
    assert e.stored()[:2] == ("40.00", True)


async def test_a_rate_removed_is_said_as_none(e: _Entry) -> None:
    await e.propose(billable=True)
    shown = await e.read()
    e.client(hourly_rate=None)
    with pytest.raises(ConflictError) as refused:
        await e.confirm(shown)
    assert refused.value.params["changes"] == "Hourly rate: none (it was 40.00 EUR)"


async def test_terms_not_sent_back_are_not_confirmed(e: _Entry) -> None:
    await e.propose(billable=True)
    before = e.stored()
    with pytest.raises(ConflictError) as refused:
        await e.confirm(await e.read(), terms=None)
    assert refused.value.code is MessageCode.DECISION_TERMS_CHANGED
    assert e.stored() == before


async def test_an_act_that_prices_nothing_has_no_terms(e: _Entry) -> None:
    """A memo corrected bills what it billed, whatever the client pays now."""
    await e.propose(memo="wrote the tests")
    shown = await e.read()
    assert next(x for x in shown["options"] if x["act"])["act"]["terms"] == {}
    e.client(hourly_rate=60)
    await e.confirm(shown, terms=None)
    assert e.stored()[0] == "100.00"


async def test_a_reader_without_the_rates_is_told_none(e: _Entry) -> None:
    """The rates are the owner's (docs/adr/0109): neither the terms nor a
    refusal carries one to a member, who reads that it is billed."""
    task = await _titled(e.case.o, "Another task")
    e.case.write("UPDATE memberships SET role = 'member' WHERE user_id = :u", u=e.case.o.user)
    await e.propose(task_id=str(task))
    shown = await e.read()
    assert next(x for x in shown["options"] if x["act"])["act"]["terms"] == {"billable": "true"}
    e.client(hourly_rate=60, default_billable=False)
    with pytest.raises(ConflictError) as refused:
        await e.confirm(shown)
    assert refused.value.params["changes"] == "Billing: not to be billed (it was to be billed)"


async def test_the_rate_is_held_until_the_act_has_billed_it(
    e: _Entry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between the comparison and the write nobody changes the rate: the
    writer waits. Without the hold it changed there and the act billed it."""
    await e.propose(billable=True)
    shown = await e.read()
    compared = person_acts._refuse_other_terms
    waited: list[bool] = []

    async def then_the_rate_changes(*args: Any) -> None:
        await compared(*args)

        def change() -> None:
            with e.case.engine.begin() as conn:
                conn.execute(sa.text("SET LOCAL lock_timeout = '300ms'"))
                conn.execute(
                    sa.text("UPDATE client_profile SET hourly_rate = 60 WHERE org_id = :o"),
                    {"o": e.case.o.org},
                )

        try:
            await asyncio.to_thread(change)
        except OperationalError:
            waited.append(True)

    monkeypatch.setattr(person_acts, "_refuse_other_terms", then_the_rate_changes)
    await e.confirm(shown)
    assert waited == [True]
    assert e.stored()[0] == "40.00"
