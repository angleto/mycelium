"""A due date from the payment terms counts from the day the invoice is
issued, and a date the person chose is never moved (docs/adr/0132 point 7,
task 2a31548a).

``test_thirty_days_count_from_the_day_of_issue`` was seen failing on 029fec2c,
where saving the draft wrote 2027-01-09 on it for good. (There
``update_draft`` still took a clock, held at the day the draft was saved.)
"""

from __future__ import annotations

import datetime as dt
import re
import uuid

import httpx
import pytest
from test_invoice_issuer_dates import (  # type: ignore[import-not-found]
    DECEMBER,
    JANUARY,
    Channel,
    Desk,
    _desk,
)

from mycelium_core.db import tenant_session
from mycelium_core.models.invoice import Invoice
from mycelium_core.services import invoice as inv

FEBRUARY_4 = dt.date(2027, 2, 4)


async def edit(desk: Desk, invoice_id: uuid.UUID, **values: object) -> Invoice:
    version = (await desk.read(invoice_id)).version
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        return await inv.update_draft(
            s,
            org_id=desk.org,
            actor_id=desk.user,
            invoice_id=invoice_id,
            expected_version=version,
            values=values,
        )


def due_in(xml: str | None) -> str | None:
    assert xml is not None
    assert "<Data>" in xml  # it is the document, so an absence means something
    found = re.findall(r"<DataScadenzaPagamento>(.*?)</DataScadenzaPagamento>", xml)
    return found[0] if found else None


async def test_thirty_days_count_from_the_day_of_issue() -> None:
    desk = await _desk()
    draft = await desk.draft(DECEMBER)
    await edit(desk, draft, payment_terms_days=30)
    await edit(desk, draft, notes="saved again")

    assert due_in(await desk.xml(draft, JANUARY)) == "2027-02-04"
    assert "2027-02-04" in await desk.pdf_text(draft, JANUARY)

    sent = await desk.send(draft, JANUARY)
    assert due_in(sent.xml) == "2027-02-04"
    assert (await desk.read(draft)).payment_due_date == FEBRUARY_4
    pdf = await desk.pdf_text(draft, JANUARY)
    assert "2027-02-04" in pdf
    assert "2027-01-09" not in pdf


async def test_what_a_draft_shows_is_counted_from_today_and_not_stored() -> None:
    desk = await _desk()
    draft = await desk.draft(DECEMBER)
    saved = await edit(desk, draft, payment_terms_days=30)
    assert (saved.payment_due_date, saved.payment_due_date_from_terms) == (None, True)
    assert (await desk.preview(draft, DECEMBER)).payment_due_date == dt.date(2027, 1, 9)
    assert (await desk.preview(draft, JANUARY)).payment_due_date == FEBRUARY_4
    # Terms changed later are counted, with nothing to clear first.
    await edit(desk, draft, payment_terms_days=60)
    assert (await desk.preview(draft, JANUARY)).payment_due_date == dt.date(2027, 3, 6)


async def set_issuer_terms(desk: Desk, days: int) -> None:
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        await inv.update_issuer_profile(
            s,
            org_id=desk.org,
            actor_id=desk.user,
            profile_id=desk.issuer,
            values={"default_payment_terms_days": days},
        )


async def test_inherited_terms_give_the_date_and_do_not_move_it_once_issued() -> None:
    """On a draft nobody edited, which used to be sent without a due date."""
    desk = await _desk(default_payment_terms_days=30)
    draft = await desk.draft(DECEMBER)
    sent = await desk.send(draft, JANUARY)
    assert due_in(sent.xml) == "2027-02-04"

    await set_issuer_terms(desk, 90)
    p = await desk.preview(draft, JANUARY)
    assert p.payment_due_date == FEBRUARY_4
    assert "2027-02-04" in await desk.pdf_text(draft, JANUARY)


async def test_a_chosen_date_is_never_moved_and_clearing_it_gives_back_the_terms() -> None:
    desk = await _desk(default_payment_terms_days=30)
    chosen = dt.date(2027, 6, 30)
    draft = await desk.draft(DECEMBER)
    saved = await edit(desk, draft, payment_due_date=chosen)
    assert saved.payment_due_date_from_terms is False
    saved = await edit(desk, draft, notes="saved again", payment_terms_days=15)
    assert saved.payment_due_date == chosen

    p = await desk.preview(draft, JANUARY)
    # What clearing it would give is known while the choice stands.
    assert (p.payment_due_date, p.computed_payment_due_date) == (chosen, dt.date(2027, 1, 20))

    saved = await edit(desk, draft, payment_due_date=None)
    assert (saved.payment_due_date, saved.payment_due_date_from_terms) == (None, True)
    assert (await desk.preview(draft, JANUARY)).payment_due_date == dt.date(2027, 1, 20)

    await edit(desk, draft, payment_due_date=chosen)
    sent = await desk.send(draft, JANUARY)
    assert due_in(sent.xml) == "2027-06-30"
    assert (await desk.read(draft)).payment_due_date == chosen


@pytest.mark.parametrize("chosen", [None, dt.date(2027, 6, 30)])
async def test_a_retry_after_a_failed_dispatch_keeps_the_due_date(chosen: dt.date | None) -> None:
    desk = await _desk(default_payment_terms_days=30)
    draft = await desk.draft(DECEMBER)
    if chosen:
        await edit(desk, draft, payment_due_date=chosen)
    with pytest.raises(httpx.ConnectError):
        await desk.send(draft, DECEMBER, Channel(httpx.ConnectError("refused")))

    # The terms of the issuer change before it is sent again: it is the same
    # document, with the same days and the same date.
    await set_issuer_terms(desk, 90)
    kept = (chosen or dt.date(2027, 1, 9)).isoformat()
    assert due_in(await desk.xml(draft, JANUARY)) == kept
    await edit(desk, draft, notes="saved in between")
    sent = await desk.send(draft, JANUARY)
    assert due_in(sent.xml) == kept
    if chosen is None:
        assert "<GiorniTerminiPagamento>30<" in (sent.xml or "")


async def test_a_document_sent_back_follows_the_terms_given_to_it() -> None:
    """Back in draft after a failed dispatch it can be edited: new terms count
    from the date it already has."""
    desk = await _desk(default_payment_terms_days=30)
    draft = await desk.draft(DECEMBER)
    with pytest.raises(httpx.ConnectError):
        await desk.send(draft, DECEMBER, Channel(httpx.ConnectError("refused")))
    await edit(desk, draft, payment_terms_days=60)
    assert due_in((await desk.send(draft, JANUARY)).xml) == "2027-02-08"


async def test_a_credit_note_counts_from_its_own_date() -> None:
    desk = await _desk(default_payment_terms_days=30)
    parent = await desk.send(await desk.draft(DECEMBER), DECEMBER)
    note = await desk.credit(parent.id, DECEMBER)
    assert due_in((await desk.send(note, JANUARY)).xml) == "2027-02-04"
    assert (await desk.read(parent.id)).payment_due_date == dt.date(2027, 1, 9)


async def test_a_composer_that_states_no_due_date_gets_none() -> None:
    """A payment connector leaves the date out when it does not know when the
    money arrived; the issuer's terms are not its story, at issue either."""
    desk = await _desk(default_payment_terms_days=30)
    draft = await desk.draft(DECEMBER, inherit_payment_defaults=False)
    await edit(desk, draft, payment_method_code="MP08", payment_conditions_code="TP02")
    assert (await desk.preview(draft, JANUARY)).payment_due_date is None
    sent = await desk.send(draft, JANUARY)
    assert "<ModalitaPagamento>MP08<" in (sent.xml or "")
    assert due_in(sent.xml) is None
