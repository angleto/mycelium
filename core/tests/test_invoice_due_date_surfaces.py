"""What an invoice says of its due date and payment terms is the same on every
surface, and stays so when the profiles change around it (docs/adr/0132 points
7 and 8, task 2a31548a).

Written by the verifier of that task. Each reading compares the XML, the PDF,
the preview and the stored row, and validates the XML against the official
schema.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid

import httpx
import pytest
from sqlalchemy import update
from test_invoice_due_date import (  # type: ignore[import-not-found]
    IBAN,
    PDF_DAYS,
    due_in,
    edit,
)
from test_invoice_issuer_dates import (  # type: ignore[import-not-found]
    DECEMBER,
    JANUARY,
    Channel,
    Desk,
    _desk,
)

from mycelium_core.db import tenant_session
from mycelium_core.models.client_profile import ClientProfile
from mycelium_core.services import invoice as inv
from mycelium_core.services.invoice_xsd import validate_fatturapa

JANUARY_9 = dt.date(2027, 1, 9)
CHOSEN = dt.date(2027, 9, 1)

#: due date shown, due date stored, whether the terms give it, days stated.
Said = tuple[dt.date | None, dt.date | None, bool, int | None]


async def said(desk: Desk, invoice_id: uuid.UUID, now: dt.datetime) -> Said:
    xml = await desk.xml(invoice_id, now)
    preview = await desk.preview(invoice_id, now)
    drawn = re.findall(r"\((.*?)\) Tj", await desk.pdf_text(invoice_id, now))
    row = await desk.read(invoice_id)
    assert validate_fatturapa(xml) == []
    due = preview.payment_due_date
    assert due_in(xml) == (due.isoformat() if due else None)
    assert due is None or due.isoformat() in drawn
    in_xml = re.findall(r"<GiorniTerminiPagamento>(.*?)<", xml)
    in_pdf = [drawn[drawn.index(PDF_DAYS) + 1]] if PDF_DAYS in drawn else []
    assert in_xml == in_pdf
    if "<DatiPagamento>" in xml:
        stated = preview.stated_terms_days
        assert in_xml == ([] if stated is None else [str(stated)])
    days = int(in_xml[0]) if in_xml else None
    return due, row.payment_due_date, row.payment_due_date_from_terms, days


async def fail(desk: Desk, invoice_id: uuid.UUID, now: dt.datetime = DECEMBER) -> None:
    with pytest.raises(httpx.ConnectError):
        await desk.send(invoice_id, now, Channel(httpx.ConnectError("refused")))


async def set_issuer(desk: Desk, **values: object) -> None:
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        await inv.update_issuer_profile(
            s, org_id=desk.org, actor_id=desk.user, profile_id=desk.issuer, values=values
        )


async def set_client_terms(desk: Desk, days: int | None) -> None:
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        await s.execute(
            update(ClientProfile)
            .where(ClientProfile.tag_id == desk.client)
            .values(default_payment_terms_days=days)
        )


@pytest.mark.parametrize(
    ("zone", "now", "days", "due"),
    [
        ("Europe/Rome", dt.datetime(2027, 1, 31, 22, 59, tzinfo=dt.UTC), 30, "2027-03-02"),
        ("Europe/Rome", dt.datetime(2027, 1, 31, 23, 1, tzinfo=dt.UTC), 30, "2027-03-03"),
        ("Europe/Rome", dt.datetime(2028, 1, 30, 12, 0, tzinfo=dt.UTC), 30, "2028-02-29"),
        ("America/New_York", dt.datetime(2027, 1, 1, 3, 0, tzinfo=dt.UTC), 30, "2027-01-30"),
        ("Pacific/Kiritimati", dt.datetime(2026, 12, 31, 10, 30, tzinfo=dt.UTC), 0, "2027-01-01"),
    ],
)
async def test_month_and_year_ends_in_the_issuers_zone(
    zone: str, now: dt.datetime, days: int, due: str
) -> None:
    desk = await _desk(timezone=zone)
    draft = await desk.draft(dt.datetime(2026, 2, 10, 12, 0, tzinfo=dt.UTC))
    await edit(desk, draft, payment_terms_days=days)
    date = dt.date.fromisoformat(due)
    assert await said(desk, draft, now) == (date, None, True, days)
    await desk.send(draft, now)
    later = dt.datetime(2029, 1, 1, tzinfo=dt.UTC)
    assert await said(desk, draft, later) == (date, date, True, days)


async def test_several_failed_sends_while_the_profiles_change() -> None:
    desk = await _desk(default_payment_terms_days=30)
    draft = await desk.draft(DECEMBER)
    await fail(desk, draft)
    first = (JANUARY_9, JANUARY_9, True, 30)
    await set_client_terms(desk, 7)
    await fail(desk, draft, JANUARY)
    assert await said(desk, draft, JANUARY) == first
    await set_client_terms(desk, None)
    await set_issuer(desk, default_payment_terms_days=None)
    await edit(desk, draft, notes="n", payment_terms_days=30, payment_due_date=None)
    await fail(desk, draft, JANUARY)
    assert await said(desk, draft, JANUARY) == first

    # Changed on purpose, and then kept in its turn.
    await edit(desk, draft, payment_terms_days=45)
    await set_client_terms(desk, 10)
    await fail(desk, draft, JANUARY)
    january_24 = dt.date(2027, 1, 24)
    assert await said(desk, draft, JANUARY) == (january_24, january_24, True, 45)


async def test_a_choice_survives_every_other_edit_and_a_failed_send() -> None:
    desk = await _desk(default_payment_terms_days=30)
    draft = await desk.draft(DECEMBER)
    await edit(desk, draft, payment_due_date=CHOSEN)
    for change in (
        {"notes": "a"},
        {"payment_method_code": "MP08"},
        {"payment_conditions_code": "TP02"},
        {"payment_terms_days": 7},
        {"payment_terms_days": None},
        {"payment_iban": IBAN},
        {"series": "ZZ"},
    ):
        await edit(desk, draft, **change)
        assert await said(desk, draft, JANUARY) == (CHOSEN, CHOSEN, False, None), change
    await fail(desk, draft)
    await set_issuer(desk, default_payment_terms_days=90)
    await edit(desk, draft, payment_due_date=CHOSEN, notes="every field sent again")
    assert await said(desk, draft, JANUARY) == (CHOSEN, CHOSEN, False, None)


async def test_a_choice_equal_to_the_computed_date_is_still_a_choice() -> None:
    desk = await _desk(default_payment_terms_days=30)
    draft = await desk.draft(DECEMBER)
    await edit(desk, draft, payment_due_date=JANUARY_9)
    assert await said(desk, draft, DECEMBER) == (JANUARY_9, JANUARY_9, False, None)
    assert await said(desk, draft, JANUARY) == (JANUARY_9, JANUARY_9, False, None)


@pytest.mark.xfail(strict=True, reason="read from today's profile once issued: task 77a7b948")
async def test_the_pdf_of_an_issued_invoice_keeps_its_payment_method() -> None:
    desk = await _desk(default_iban=IBAN)
    draft = await desk.draft(DECEMBER)
    await desk.send(draft, DECEMBER)
    before = await desk.pdf_text(draft, JANUARY)
    await set_issuer(desk, default_payment_method_code="MP08")
    assert await desk.pdf_text(draft, JANUARY) == before


@pytest.mark.xfail(strict=True, reason="a save takes today's IBAN: task 77a7b948")
async def test_a_save_after_a_failed_send_adds_no_iban() -> None:
    desk = await _desk()
    draft = await desk.draft(DECEMBER)
    await fail(desk, draft)
    await set_issuer(desk, default_iban=IBAN)
    await edit(desk, draft, notes="only the notes")
    assert "<DatiPagamento>" not in await desk.xml(draft, JANUARY)
