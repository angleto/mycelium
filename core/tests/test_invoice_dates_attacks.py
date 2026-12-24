"""Attacks on the dates of an invoice, written by the check of task b710ca8b
(docs/adr/0132): every surface to the second of midnight in five zones, issues
running together across the year, a real wait on the counter's lock, a retry in
the new year, and names that load as files and are no zone.

They passed on 029fec2c. They guard the change, and were not seen failing on a
defect; those that were are in test_invoice_issuer_dates.py, whose harness this
module uses."""

from __future__ import annotations

import asyncio
import datetime as dt
import pathlib
import sys
import uuid

import httpx
import pytest

from mycelium_core.db import tenant_session
from mycelium_core.errors import DomainError
from mycelium_core.models.invoice import Invoice
from mycelium_core.services import invoice as inv

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from test_invoice_issuer_dates import (  # the harness of that suite
    Channel,
    _desk,
    at,
    cited_date,
    data_of,
)


def _utc(*parts: int) -> dt.datetime:
    return dt.datetime(*parts, tzinfo=dt.UTC)


@pytest.mark.parametrize(
    "zone,instant,date",
    [
        ("Europe/Rome", _utc(2026, 12, 31, 22, 59, 59), "2026-12-31"),
        ("Europe/Rome", _utc(2026, 12, 31, 23, 0, 0), "2027-01-01"),
        # DST starts 2026-03-29 01:00 UTC, ends 2026-10-25 01:00 UTC
        ("Europe/Rome", _utc(2026, 3, 28, 22, 59, 59), "2026-03-28"),
        ("Europe/Rome", _utc(2026, 3, 28, 23, 0, 0), "2026-03-29"),
        ("Europe/Rome", _utc(2026, 3, 29, 21, 59, 59), "2026-03-29"),
        ("Europe/Rome", _utc(2026, 3, 29, 22, 0, 0), "2026-03-30"),
        ("Europe/Rome", _utc(2026, 10, 24, 21, 59, 59), "2026-10-24"),
        ("Europe/Rome", _utc(2026, 10, 24, 22, 0, 0), "2026-10-25"),
        ("Europe/Rome", _utc(2026, 10, 25, 22, 59, 59), "2026-10-25"),
        ("Europe/Rome", _utc(2026, 10, 25, 23, 0, 0), "2026-10-26"),
        ("America/New_York", _utc(2027, 1, 1, 4, 59, 59), "2026-12-31"),
        ("America/New_York", _utc(2027, 1, 1, 5, 0, 0), "2027-01-01"),
        ("Pacific/Kiritimati", _utc(2026, 12, 31, 10, 0, 0), "2027-01-01"),
        ("Pacific/Pago_Pago", _utc(2027, 1, 1, 10, 59, 59), "2026-12-31"),
    ],
)
async def test_all_surfaces_agree(zone: str, instant: dt.datetime, date: str) -> None:
    d = await _desk(timezone=zone)
    did = await d.draft(instant)
    y = int(date[:4])
    p = await d.preview(did, instant)
    assert (p.document_date.isoformat(), p.year) == (date, y)
    assert data_of(await d.xml(did, instant)) == date
    assert date in await d.pdf_text(did, instant)
    sent = await d.send(did, instant)
    assert (sent.document_date.isoformat(), sent.year, sent.number, data_of(sent.xml)) == (
        date,
        y,
        1,
        date,
    )
    later = _utc(2028, 6, 1, 12)
    assert date in await d.pdf_text(did, later)
    assert data_of(await d.xml(did, later)) == date
    note = await d.credit(did, later)
    assert cited_date(await d.xml(note, later)) == date
    n = await d.send(note, later)
    assert (n.year, n.number, cited_date(n.xml)) == (2028, 1, date)


async def test_concurrent_issues_no_gap_no_duplicate_mixed_years() -> None:
    d = await _desk()
    ids = [await d.draft(_utc(2026, 12, 10, 10)) for _ in range(12)]

    # half say 31 Dec, half 1 Jan
    async def go(k: int, i: uuid.UUID) -> Invoice:
        return await d.send(i, _utc(2026, 12, 31, 22, 30) if k % 2 else _utc(2026, 12, 31, 23, 30))

    rows = await asyncio.gather(*(go(k, i) for k, i in enumerate(ids)))
    by: dict[int, list[int | None]] = {2026: [], 2027: []}
    for r in rows:
        assert data_of(r.xml)[:4] == str(r.year)
        by[r.year].append(r.number)
    assert sorted(by[2026]) == list(range(1, 7)) and sorted(by[2027]) == list(range(1, 7))
    assert await d.counters() == {2026: 6, 2027: 6}


async def test_wait_on_the_lock_across_midnight_real_lock() -> None:
    d = await _desk()
    await d.send(await d.draft(_utc(2026, 12, 1, 10)), _utc(2026, 12, 1, 10))
    waiter = await d.draft(_utc(2026, 12, 10, 10))
    now = [_utc(2026, 12, 31, 22, 59, 59)]
    async with tenant_session(str(d.org), str(d.user)) as s:
        await inv._lock_counter(
            s, org_id=d.org, issuer_profile_id=d.issuer, series="CLIENTSP", year=2026
        )
        t = asyncio.create_task(d.send(waiter, lambda: now[0]))
        await asyncio.sleep(2)
        assert not t.done()  # really waiting
        now[0] = _utc(2026, 12, 31, 23, 0, 1)
        await s.commit()
    r = await t
    assert (r.year, r.number, data_of(r.xml)) == (2027, 1, "2027-01-01")
    assert await d.counters() == {2026: 1, 2027: 1}


async def test_failed_dispatch_then_retry_next_year_and_a_new_one() -> None:
    d = await _desk()
    a = await d.draft(_utc(2026, 12, 31, 22, 30))
    with pytest.raises(httpx.ConnectError):
        await d.send(a, _utc(2026, 12, 31, 22, 30), Channel(httpx.ConnectError("x")))
    row = await d.read(a)
    assert (row.state.value, row.number, row.year, row.xml) == ("draft", 1, 2026, None)
    b = await d.send(await d.draft(_utc(2027, 1, 2, 9)), _utc(2027, 1, 2, 9))
    r = await d.send(a, _utc(2027, 1, 3, 9))
    assert (r.number, r.year, data_of(r.xml)) == (1, 2026, "2026-12-31")
    assert (b.number, b.year) == (1, 2027)
    assert await d.counters() == {2026: 1, 2027: 1}


async def test_editing_a_failed_draft_after_new_year() -> None:
    """terms edited on a document already dated: due date counts from its own date"""
    d = await _desk()
    a = await d.draft(_utc(2026, 12, 31, 22, 30))
    with pytest.raises(httpx.ConnectError):
        await d.send(a, _utc(2026, 12, 31, 22, 30), Channel(httpx.ConnectError("x")))
    row = await d.read(a)
    async with tenant_session(str(d.org), str(d.user)) as s:
        c = await inv.update_draft(
            s,
            org_id=d.org,
            actor_id=d.user,
            invoice_id=a,
            expected_version=row.version,
            values={"payment_terms_days": 10},
            clock=at(_utc(2027, 2, 1, 9)),
        )
        assert c.payment_due_date == dt.date(2027, 1, 10)


@pytest.mark.parametrize(
    "bad",
    [
        "Europe",
        "Europe/",
        "zone.tab",
        "tzdata.zi",
        "leapseconds",
        "europe/rome!",
        "../etc/passwd",
        "/etc/localtime",
        "Europe/Rome\x00",
        "localtime",
        "posixrules",
        "Factory",
        "Mars/Phobos",
        "+02:00",
        "à",
        "right/Europe/Rome",
        "posix/Europe/Rome",
        "America",
    ],
)
async def test_invalid_zone(bad: str) -> None:
    with pytest.raises(DomainError) as refused:
        await _desk(timezone=bad)
    assert refused.value.code == "user.timezone_invalid"
