"""The dates of an invoice are calendar dates in the issuer's time zone
(docs/adr/0132, task b710ca8b).

The clock is injected and held still. Every test whose name says Rome, and
the ones about a December draft, a credit note across the year and the wait
on the counter, was seen failing on 80845a50 plus the injected clock alone
(the commit before the fix), where each date was the UTC one and a draft kept
the year it was drafted in.
"""

from __future__ import annotations

import base64
import datetime as dt
import re
import uuid
import zlib
from collections.abc import Callable, Iterator
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import DomainError
from mycelium_core.models.invoice import (
    ConservationStatus,
    Invoice,
    InvoiceCounter,
    InvoiceState,
)
from mycelium_core.sdi_channel import IntermediaryIdentity, TransmitResult
from mycelium_core.services import invoice as inv
from mycelium_core.services.auth import signup
from mycelium_core.services.sdi_inbound import ParsedNotification
from mycelium_core.services.taxonomy import ClientInput, create_client

#: 00:30 on 1 January in Rome, still 31 December in UTC.
NEW_YEAR_IN_ROME = dt.datetime(2026, 12, 31, 23, 30, tzinfo=dt.UTC)
DECEMBER = dt.datetime(2026, 12, 10, 10, 0, tzinfo=dt.UTC)
JANUARY = dt.datetime(2027, 1, 5, 10, 0, tzinfo=dt.UTC)


def at(instant: dt.datetime) -> Callable[[], dt.datetime]:
    return lambda: instant


class Channel:
    """The self-transmitting channel, with a scripted outcome per send."""

    name = "sdicoop"
    intermediary: IntermediaryIdentity | None = None

    def __init__(self, *outcomes: Exception | None) -> None:
        self.outcomes = list(outcomes)

    async def transmit(self, *, xml: str, invoice_id: str, filename: str) -> TransmitResult:
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if outcome is not None:
            raise outcome
        return TransmitResult(
            identificativo_sdi=f"SDI{uuid.uuid4().hex[:10].upper()}",
            conservation=ConservationStatus.ade_pending,
            channel=self.name,
        )


class Desk:
    """One workspace with an issuer and a client; each call is a request."""

    def __init__(self, org: uuid.UUID, user: uuid.UUID, issuer: uuid.UUID, client: uuid.UUID):
        self.org, self.user, self.issuer, self.client = org, user, issuer, client

    async def draft(self, now: dt.datetime, **fields: object) -> uuid.UUID:
        async with tenant_session(str(self.org), str(self.user)) as s:
            d = await inv.create_draft(
                s,
                org_id=self.org,
                actor_id=self.user,
                client_tag_id=self.client,
                clock=at(now),
                **fields,  # type: ignore[arg-type]
            )
            await inv.add_line(
                s,
                org_id=self.org,
                actor_id=self.user,
                invoice_id=d.id,
                expected_version=d.version,
                description="svc",
                unit_price=Decimal(100),
            )
            return d.id

    async def read(self, invoice_id: uuid.UUID) -> Invoice:
        async with tenant_session(str(self.org), str(self.user)) as s:
            return await inv.get_invoice(
                s, org_id=self.org, actor_id=self.user, invoice_id=invoice_id
            )

    async def send(
        self,
        invoice_id: uuid.UUID,
        now: dt.datetime | Callable[[], dt.datetime],
        channel: Channel | None = None,
    ) -> Invoice:
        version = (await self.read(invoice_id)).version
        async with tenant_session(str(self.org), str(self.user)) as s:
            return await inv.transmit(
                s,
                org_id=self.org,
                actor_id=self.user,
                invoice_id=invoice_id,
                expected_version=version,
                channel=channel or Channel(),
                clock=at(now) if isinstance(now, dt.datetime) else now,
            )

    async def preview(self, invoice_id: uuid.UUID, now: dt.datetime) -> inv.InvoicePreview:
        async with tenant_session(str(self.org), str(self.user)) as s:
            _, p = await inv.get_preview(
                s, org_id=self.org, actor_id=self.user, invoice_id=invoice_id, clock=at(now)
            )
            return p

    async def xml(self, invoice_id: uuid.UUID, now: dt.datetime) -> str:
        async with tenant_session(str(self.org), str(self.user)) as s:
            return await inv.get_xml_preview(
                s, org_id=self.org, actor_id=self.user, invoice_id=invoice_id, clock=at(now)
            )

    async def pdf_text(self, invoice_id: uuid.UUID, now: dt.datetime) -> str:
        async with tenant_session(str(self.org), str(self.user)) as s:
            _, pdf = await inv.render_pdf(
                s, org_id=self.org, actor_id=self.user, invoice_id=invoice_id, clock=at(now)
            )
        return _pdf_text(pdf)

    async def credit(self, parent: uuid.UUID, now: dt.datetime) -> uuid.UUID:
        async with tenant_session(str(self.org), str(self.user)) as s:
            note = await inv.create_credit_note(
                s,
                org_id=self.org,
                actor_id=self.user,
                parent_invoice_id=parent,
                clock=at(now),
            )
            return note.id

    async def counters(self) -> dict[int, int]:
        async with tenant_session(str(self.org), str(self.user)) as s:
            rows = (await s.execute(select(InvoiceCounter))).scalars().all()
            return {c.year: c.last_number for c in rows}


def _pdf_text(pdf: bytes) -> str:
    """The text drawn on the pages: every content stream, decoded."""
    out = b""
    for raw in re.findall(rb"stream\r?\n(.*?)endstream", pdf, re.S):
        body = raw.strip()
        if body.endswith(b"~>"):
            out += zlib.decompress(base64.a85decode(body.removesuffix(b"~>")))
    text = out.decode("latin-1")
    assert " Tj" in text  # the decoding found drawn text, so an absence means something
    return text


def data_of(xml: str | None) -> str:
    assert xml is not None
    return re.findall(r"<DatiGeneraliDocumento>.*?<Data>(.*?)</Data>", xml, re.S)[0]


def cited_date(xml: str | None) -> str:
    assert xml is not None
    return re.findall(r"<DatiFattureCollegate>.*?<Data>(.*?)</Data>", xml, re.S)[0]


async def _desk(**issuer: object) -> Desk:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="Dates",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        profile = await inv.create_issuer_profile(
            s,
            org_id=r.org_id,
            actor_id=r.user_id,
            label="Principale",
            legal_name="Acme Srl",
            vat_number="01234567890",
            address="Via Roma 1",
            postal_code="00100",
            city="Roma",
            is_default=True,
            **issuer,  # type: ignore[arg-type]
        )
        client = await create_client(
            s,
            org_id=r.org_id,
            actor_id=r.user_id,
            name="Client SpA",
            profile=ClientInput(
                legal_name="Client SpA",
                country_code="IT",
                vat_number="09876543210",
                sdi_code="ABCDEFG",
                address="Via Milano 2",
                postal_code="20100",
                city="Milano",
                province="MI",
            ),
        )
        return Desk(r.org_id, r.user_id, profile.id, client.id)


# --- the same instant, two issuers -----------------------------------------


async def test_new_year_in_rome_every_date_says_1_january() -> None:
    desk = await _desk()
    draft = await desk.draft(NEW_YEAR_IN_ROME)
    assert (await desk.read(draft)).year == 2027

    p = await desk.preview(draft, NEW_YEAR_IN_ROME)
    assert (p.document_date, p.year) == (dt.date(2027, 1, 1), 2027)
    assert data_of(await desk.xml(draft, NEW_YEAR_IN_ROME)) == "2027-01-01"
    assert "2027-01-01" in await desk.pdf_text(draft, NEW_YEAR_IN_ROME)

    sent = await desk.send(draft, NEW_YEAR_IN_ROME)
    assert data_of(sent.xml) == "2027-01-01"
    assert (sent.year, sent.number) == (2027, 1)
    # The instant itself is what it was: only the calendar reading of it moved.
    assert sent.issued_at == NEW_YEAR_IN_ROME
    assert "2027-01-01" in await desk.pdf_text(draft, JANUARY)


async def test_the_same_instant_for_an_issuer_in_utc_is_31_december() -> None:
    desk = await _desk(timezone="UTC")
    draft = await desk.draft(NEW_YEAR_IN_ROME)
    p = await desk.preview(draft, NEW_YEAR_IN_ROME)
    assert (p.document_date, p.year) == (dt.date(2026, 12, 31), 2026)
    assert "2026-12-31" in await desk.pdf_text(draft, NEW_YEAR_IN_ROME)
    sent = await desk.send(draft, NEW_YEAR_IN_ROME)
    assert data_of(sent.xml) == "2026-12-31"
    assert (sent.year, sent.number) == (2026, 1)


@pytest.mark.parametrize(
    ("instant", "expected"),
    [
        # Rome is two hours ahead in summer and one in winter: 22:30 UTC is
        # past midnight in June and not in December.
        (dt.datetime(2026, 6, 30, 22, 30, tzinfo=dt.UTC), "2026-07-01"),
        (dt.datetime(2026, 12, 30, 22, 30, tzinfo=dt.UTC), "2026-12-30"),
    ],
)
async def test_rome_follows_summer_time(instant: dt.datetime, expected: str) -> None:
    desk = await _desk()
    sent = await desk.send(await desk.draft(instant), instant)
    assert data_of(sent.xml) == expected


async def test_the_due_date_counts_from_the_date_in_rome() -> None:
    desk = await _desk()
    draft = await desk.draft(NEW_YEAR_IN_ROME)
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        row = await inv.get_invoice(s, org_id=desk.org, actor_id=desk.user, invoice_id=draft)
        changed = await inv.update_draft(
            s,
            org_id=desk.org,
            actor_id=desk.user,
            invoice_id=draft,
            expected_version=row.version,
            values={"payment_terms_days": 30},
            clock=at(NEW_YEAR_IN_ROME),
        )
        assert changed.payment_due_date == dt.date(2027, 1, 31)


# --- the year is that of the date it is issued on ---------------------------


async def test_a_december_draft_issued_in_january_is_numbered_in_january() -> None:
    desk = await _desk()
    old = await desk.draft(DECEMBER)
    late = await desk.draft(DECEMBER)
    assert (await desk.send(old, DECEMBER)).number == 1

    # What the person sees before sending is what is sent.
    p = await desk.preview(late, JANUARY)
    assert (p.year, p.number, p.document_date) == (2027, "CLIENTSP-1", dt.date(2027, 1, 5))

    sent = await desk.send(late, JANUARY)
    assert (sent.year, sent.number, data_of(sent.xml)) == (2027, 1, "2027-01-05")
    # The sequence of 2026 has not moved, and that of 2027 goes on from here.
    assert await desk.counters() == {2026: 1, 2027: 1}
    following = await desk.send(await desk.draft(JANUARY), JANUARY)
    assert (following.year, following.number) == (2027, 2)


async def test_a_number_assigned_elsewhere_keeps_its_label_and_takes_the_year_of_its_date() -> None:
    desk = await _desk()
    sent = await desk.send(await desk.draft(DECEMBER, number_label="PROV-0046"), JANUARY)
    assert (sent.number, sent.number_label, sent.year) == (None, "PROV-0046", 2027)
    assert "<Numero>PROV-0046</Numero>" in (sent.xml or "")
    assert await desk.counters() == {}


async def test_a_credit_note_is_numbered_in_its_own_year_and_cites_the_date_in_rome() -> None:
    desk = await _desk()
    before = dt.datetime(2026, 12, 30, 23, 30, tzinfo=dt.UTC)  # 31 December in Rome
    parent = await desk.send(await desk.draft(before), before)
    assert (parent.year, parent.number) == (2026, 1)

    note = await desk.credit(parent.id, JANUARY)
    assert (await desk.read(note)).year == 2027
    assert cited_date(await desk.xml(note, JANUARY)) == "2026-12-31"
    sent = await desk.send(note, JANUARY)
    assert (sent.year, sent.number, data_of(sent.xml)) == (2027, 1, "2027-01-05")
    assert cited_date(sent.xml) == "2026-12-31"


async def test_midnight_passing_while_the_counter_is_awaited() -> None:
    """The date is read again once the counter is held: the wait for it can
    cross midnight, and a number of the year just ended must not be spent on a
    document dated in the new one."""
    desk = await _desk()
    draft = await desk.draft(DECEMBER)
    before = dt.datetime(2026, 12, 31, 22, 59, 59, tzinfo=dt.UTC)
    after = dt.datetime(2026, 12, 31, 23, 0, 1, tzinfo=dt.UTC)

    def ticking() -> Iterator[dt.datetime]:
        yield before
        while True:
            yield after

    ticks = ticking()
    sent = await desk.send(draft, lambda: next(ticks))
    assert (sent.year, sent.number, data_of(sent.xml)) == (2027, 1, "2027-01-01")
    assert (await desk.counters()).get(2026, 0) == 0


# --- an issued document keeps its date --------------------------------------


async def test_a_retry_after_a_failed_dispatch_keeps_number_year_and_date() -> None:
    desk = await _desk()
    draft = await desk.draft(DECEMBER)
    with pytest.raises(httpx.ConnectError):
        await desk.send(draft, DECEMBER, Channel(httpx.ConnectError("refused")))
    back = await desk.read(draft)
    assert (back.state, back.year, back.number) == (InvoiceState.draft, 2026, 1)

    p = await desk.preview(draft, JANUARY)
    assert (p.year, p.number, p.document_date) == (2026, "CLIENTSP-1", dt.date(2026, 12, 10))
    sent = await desk.send(draft, JANUARY)
    assert (sent.year, sent.number, data_of(sent.xml)) == (2026, 1, "2026-12-10")


async def test_a_scarto_sent_again_in_january_keeps_number_year_and_date() -> None:
    desk = await _desk()
    first = await desk.send(await desk.draft(DECEMBER), DECEMBER)
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        assert first.identificativo_sdi is not None
        rejected = await inv.ingest_active_notification(
            s,
            org_id=desk.org,
            actor_id=desk.user,
            parsed=ParsedNotification(
                outcome="NS",
                identificativo_sdi=first.identificativo_sdi,
                message_id="MSG-NS-1",
                file_name="IT_NS_001.xml",
                esito=None,
                raw_xml=b"<ns3:NotificaScarto/>",
            ),
        )
        await inv.reopen_rejected(
            s,
            org_id=desk.org,
            actor_id=desk.user,
            invoice_id=first.id,
            expected_version=rejected.version,
        )
    again = await desk.send(first.id, JANUARY)
    assert (again.year, again.number, data_of(again.xml)) == (2026, 1, "2026-12-10")


async def test_moving_the_issuer_to_another_zone_leaves_issued_documents_alone() -> None:
    desk = await _desk()
    sent = await desk.send(await desk.draft(NEW_YEAR_IN_ROME), NEW_YEAR_IN_ROME)
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        await inv.update_issuer_profile(
            s,
            org_id=desk.org,
            actor_id=desk.user,
            profile_id=desk.issuer,
            values={"timezone": "America/New_York"},
        )
    p = await desk.preview(sent.id, JANUARY)
    assert (p.document_date, p.year, p.number) == (dt.date(2027, 1, 1), 2027, "CLIENTSP-1")
    assert "2027-01-01" in await desk.pdf_text(sent.id, JANUARY)
    note = await desk.credit(sent.id, JANUARY)
    assert cited_date(await desk.xml(note, JANUARY)) == "2027-01-01"


# --- the zone of the profile ------------------------------------------------


@pytest.mark.parametrize(
    ("issuer", "zone"),
    [
        ({}, "Europe/Rome"),
        ({"country_code": "DE", "vat_number": "123456789"}, "UTC"),
        # The prefix of the VAT number decides the country, so it decides here.
        ({"vat_number": "DE123456789"}, "UTC"),
        ({"country_code": "DE", "vat_number": "123456789", "timezone": "Europe/Berlin"}, None),
    ],
)
async def test_the_default_zone_follows_the_country(
    issuer: dict[str, object], zone: str | None
) -> None:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="Zone",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        p = await inv.create_issuer_profile(
            s,
            org_id=r.org_id,
            actor_id=r.user_id,
            label="Principale",
            legal_name="Acme",
            **issuer,  # type: ignore[arg-type]
        )
        assert p.timezone == (zone or issuer["timezone"])


@pytest.mark.parametrize("zone", ["Rome", "+01:00", "localtime", "Factory", "../etc/passwd"])
async def test_a_zone_that_is_not_an_iana_name_is_refused(zone: str) -> None:
    desk = await _desk()
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        with pytest.raises(DomainError) as refused:
            await inv.update_issuer_profile(
                s,
                org_id=desk.org,
                actor_id=desk.user,
                profile_id=desk.issuer,
                values={"timezone": zone},
            )
        assert refused.value.code.value == "user.timezone_invalid"
