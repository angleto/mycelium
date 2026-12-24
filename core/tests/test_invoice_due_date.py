"""A due date from the payment terms counts from the day the invoice is
issued; a date the person chose is never moved, and is stated without the days
of the terms (docs/adr/0132 points 7 and 8, task 2a31548a).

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
from mycelium_core.models.invoice import Invoice, IssuerProfile
from mycelium_core.sdi_channel import TransmitResult
from mycelium_core.services import invoice as inv
from mycelium_core.services.payment_methods import due_date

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


def days_in(xml: str | None) -> str | None:
    assert xml is not None
    assert "<DettaglioPagamento>" in xml  # the block is there, so an absence is one of the days
    found = re.findall(r"<GiorniTerminiPagamento>(.*?)</GiorniTerminiPagamento>", xml)
    return found[0] if found else None


#: The courtesy PDF's label for the days, in the client's default language.
PDF_DAYS = "Giorni termini"


class Recording(Channel):
    """Keeps what each send carried, the refused ones too."""

    def __init__(self, *outcomes: Exception | None) -> None:
        super().__init__(*outcomes)
        self.sent: list[str] = []

    async def transmit(self, *, xml: str, invoice_id: str, filename: str) -> TransmitResult:
        self.sent.append(xml)
        return await super().transmit(xml=xml, invoice_id=invoice_id, filename=filename)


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
    assert days_in(sent.xml) == (None if chosen else "30")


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
    # No date was chosen, so nothing answers in place of the days.
    assert days_in(sent.xml) == "30"


# --- a chosen date is stated alone ------------------------------------------
#
# Seen failing on 64627585, which stated the days beside a chosen date, and on
# a resend stated 90 where the first attempt had said 30.


@pytest.mark.parametrize("own_days", [None, 15])
async def test_a_chosen_date_is_stated_without_the_days(own_days: int | None) -> None:
    """Thirty days and a date sixty days away are two answers to one question:
    the document gives the person's."""
    desk = await _desk(default_payment_terms_days=30)
    draft = await desk.draft(DECEMBER)
    await edit(desk, draft, payment_terms_days=own_days, payment_due_date=dt.date(2027, 6, 30))
    xml = await desk.xml(draft, JANUARY)
    assert (due_in(xml), days_in(xml)) == ("2027-06-30", None)
    pdf = await desk.pdf_text(draft, JANUARY)
    assert "2027-06-30" in pdf
    assert PDF_DAYS not in pdf

    # Cleared, the terms answer again, with the days and the date they give.
    await edit(desk, draft, payment_due_date=None)
    days, due = ("15", "2027-01-20") if own_days else ("30", "2027-02-04")
    xml = await desk.xml(draft, JANUARY)
    assert (due_in(xml), days_in(xml)) == (due, days)
    assert PDF_DAYS in await desk.pdf_text(draft, JANUARY)

    await edit(desk, draft, payment_due_date=dt.date(2027, 6, 30))
    sent = await desk.send(draft, JANUARY)
    assert (due_in(sent.xml), days_in(sent.xml)) == ("2027-06-30", None)
    assert PDF_DAYS not in await desk.pdf_text(draft, JANUARY)


@pytest.mark.parametrize("chosen", [None, dt.date(2027, 6, 30)])
async def test_a_resend_says_what_the_first_attempt_said(chosen: dt.date | None) -> None:
    desk = await _desk(default_payment_terms_days=30)
    draft = await desk.draft(DECEMBER)
    if chosen:
        await edit(desk, draft, payment_due_date=chosen)
    channel = Recording(httpx.ConnectError("refused"))
    with pytest.raises(httpx.ConnectError):
        await desk.send(draft, DECEMBER, channel)
    await set_issuer_terms(desk, 90)
    await desk.send(draft, JANUARY, channel)
    first, second = ((due_in(x), days_in(x)) for x in channel.sent)
    assert first == second == (("2027-06-30", None) if chosen else ("2027-01-09", "30"))


async def test_a_choice_changed_on_a_document_sent_back_changes_the_days_with_it() -> None:
    desk = await _desk(default_payment_terms_days=30)
    draft = await desk.draft(DECEMBER)
    with pytest.raises(httpx.ConnectError):
        await desk.send(draft, DECEMBER, Channel(httpx.ConnectError("refused")))
    await edit(desk, draft, payment_due_date=dt.date(2027, 6, 30))
    xml = await desk.xml(draft, JANUARY)
    assert (due_in(xml), days_in(xml)) == ("2027-06-30", None)
    await edit(desk, draft, payment_due_date=None)
    sent = await desk.send(draft, JANUARY)
    assert (due_in(sent.xml), days_in(sent.xml)) == ("2027-01-09", "30")


async def test_an_invoice_that_stated_both_goes_on_stating_both() -> None:
    """What was issued before a chosen date was stated alone does not change:
    neither its PDF, drawn again at each request, nor its XML if it is sent
    again."""
    desk = await _desk(default_payment_terms_days=90)
    draft = await desk.draft(DECEMBER)
    await edit(desk, draft, payment_due_date=dt.date(2027, 6, 30))
    with pytest.raises(httpx.ConnectError):
        await desk.send(draft, DECEMBER, Channel(httpx.ConnectError("refused")))
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        row = await inv.get_invoice(s, org_id=desk.org, actor_id=desk.user, invoice_id=draft)
        # As migration 0131 leaves one issued before.
        row.stated_terms_days = row.payment_terms_days = 30
    await edit(desk, draft, notes="saved again", payment_terms_days=30)
    assert PDF_DAYS in await desk.pdf_text(draft, JANUARY)
    sent = await desk.send(draft, JANUARY)
    assert (due_in(sent.xml), days_in(sent.xml)) == ("2027-06-30", "30")
    assert PDF_DAYS in await desk.pdf_text(draft, JANUARY)


# --- what the terms were is recorded with the date --------------------------
#
# Seen failing on 64627585, where "no terms" at the issue was stored as NULL
# and read as "inherit", and any save counted the due date again. With no IBAN
# and no save in between, "no terms" stayed none there too.

IBAN = "IT60X0542811101000000123456"


@pytest.mark.parametrize("iban", [None, IBAN])
@pytest.mark.parametrize("saved", [False, True])
async def test_no_terms_at_the_issue_stay_none(iban: str | None, saved: bool) -> None:
    desk = await _desk(default_iban=iban)
    draft = await desk.draft(DECEMBER)
    channel = Recording(httpx.ConnectError("refused"))
    with pytest.raises(httpx.ConnectError):
        await desk.send(draft, DECEMBER, channel)
    await set_issuer_terms(desk, 30)
    if saved:
        # As the web saves: every field, the empty terms among them.
        await edit(desk, draft, notes="n", payment_terms_days=None, payment_due_date=None)
    shown = await desk.preview(draft, JANUARY)
    assert shown.payment_due_date is None
    sent = await desk.send(draft, JANUARY, channel)
    assert sent.payment_due_date is None
    for xml in channel.sent:
        assert ("<DatiPagamento>" in xml) == (iban is not None)
        assert "<GiorniTerminiPagamento>" not in xml
        assert due_in(xml) is None
    assert shown.stated_terms_days is None


@pytest.mark.parametrize("saved", [False, True])
async def test_a_cleared_choice_counts_the_terms_of_the_issue(saved: bool) -> None:
    desk = await _desk(default_payment_terms_days=30)
    draft = await desk.draft(DECEMBER)
    await edit(desk, draft, payment_due_date=dt.date(2027, 6, 30))
    with pytest.raises(httpx.ConnectError):
        await desk.send(draft, DECEMBER, Channel(httpx.ConnectError("refused")))
    await edit(desk, draft, payment_due_date=None)
    await set_issuer_terms(desk, 90)
    if saved:
        await edit(desk, draft, notes="only the notes")
    shown = await desk.preview(draft, JANUARY)
    assert shown.payment_due_date == dt.date(2027, 1, 9)
    sent = await desk.send(draft, JANUARY)
    assert (due_in(sent.xml), days_in(sent.xml)) == ("2027-01-09", "30")
    assert shown.stated_terms_days == 30


async def test_terms_emptied_on_a_document_sent_back_are_inherited_once() -> None:
    """Emptying the terms asks for the inherited ones, as on any draft, and
    they are recorded in their turn."""
    desk = await _desk(default_payment_terms_days=30)
    draft = await desk.draft(DECEMBER)
    with pytest.raises(httpx.ConnectError):
        await desk.send(draft, DECEMBER, Channel(httpx.ConnectError("refused")))
    await set_issuer_terms(desk, 60)
    await edit(desk, draft, payment_terms_days=None)
    await set_issuer_terms(desk, 90)
    sent = await desk.send(draft, JANUARY)
    assert (due_in(sent.xml), days_in(sent.xml)) == ("2027-02-08", "60")


async def test_a_connector_with_no_payment_block_gets_none_at_the_issue() -> None:
    """The issuer's terms alone open no block, before the issue or after."""
    desk = await _desk(default_payment_terms_days=30)
    draft = await desk.draft(DECEMBER, inherit_payment_defaults=False)
    assert (await desk.preview(draft, JANUARY)).stated_terms_days is None
    sent = await desk.send(draft, JANUARY)
    assert "<DatiPagamento>" not in (sent.xml or "")
    assert PDF_DAYS not in await desk.pdf_text(draft, JANUARY)


async def test_an_invoice_issued_with_no_terms_never_takes_the_issuers_later_ones() -> None:
    """The PDF is drawn again at each request, and agrees with the XML that
    was filed. Seen failing on 029fec2c and 64627585, whose PDF gained the 30
    days, and here with ``effective_terms_days`` inheriting again."""
    desk = await _desk(default_iban=IBAN)
    draft = await desk.draft(DECEMBER)
    sent = await desk.send(draft, DECEMBER)
    before = await desk.pdf_text(draft, JANUARY)
    await set_issuer_terms(desk, 30)
    assert await desk.pdf_text(draft, JANUARY) == before
    assert days_in(sent.xml) is None
    assert PDF_DAYS not in before
    shown = await desk.preview(draft, JANUARY)
    assert (shown.payment_due_date, shown.computed_payment_due_date) == (None, None)


def test_the_stored_due_date_is_the_answer_once_issued() -> None:
    """Whatever the terms would give today, by either road: from the profile
    or from the document's own days. Seen failing with ``due_date`` counting
    it on an issued document too."""
    row = Invoice(
        document_date=dt.date(2026, 12, 10),
        payment_due_date_from_terms=True,
        payment_due_date=dt.date(2027, 1, 9),
        payment_terms_days=60,
    )
    issuer = IssuerProfile(default_payment_terms_days=90)
    assert due_date(row, None, issuer, dt.date(2027, 1, 5)) == dt.date(2027, 1, 9)
    row.payment_due_date = row.payment_terms_days = None
    assert due_date(row, None, issuer, dt.date(2027, 1, 5)) is None


@pytest.mark.parametrize("own", [False, True])
async def test_zero_days_are_due_on_the_day_of_issue(own: bool) -> None:
    """Zero days are terms, not the lack of them. Seen failing with
    ``due_date_from_terms`` testing ``not days``."""
    desk = await _desk(default_payment_terms_days=30 if own else 0)
    draft = await desk.draft(DECEMBER)
    if own:
        await edit(desk, draft, payment_terms_days=0)
    xml = await desk.xml(draft, JANUARY)
    assert (due_in(xml), days_in(xml)) == ("2027-01-05", "0")
    sent = await desk.send(draft, JANUARY)
    assert (due_in(sent.xml), days_in(sent.xml)) == ("2027-01-05", "0")
    assert (sent.payment_due_date, sent.payment_terms_days) == (dt.date(2027, 1, 5), 0)
    assert PDF_DAYS in await desk.pdf_text(draft, JANUARY)
