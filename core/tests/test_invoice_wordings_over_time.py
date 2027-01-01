"""What a document says when the issuer's statutory wordings change around it
(docs/adr/0054 points 2 and 6, task 2f46331f).

Seen failing on 80610c399, the commit before the fix:

* a draft written under one wording and read under another carried both, in the
  XML and on the PDF, because creating it had copied the first wording into
  ``purpose`` (the three ``*_carries_*_alone`` tests);
* the stamp-duty wording of an issued document followed the profile
  (``test_an_issued_document_keeps_every_wording_it_was_issued_with``);
* any string of up to four characters was stored as a tax regime.
"""

from __future__ import annotations

import datetime as dt
import pathlib
import re
import uuid

import httpx
import pytest
from _pdf_text import pdf_text
from test_invoice_issuer_dates import (  # type: ignore[import-not-found]
    JANUARY,
    Channel,
    Desk,
    _desk,
)

from mycelium_core.db import tenant_session
from mycelium_core.errors import DomainError
from mycelium_core.models.invoice import InvoiceState, IssuerProfile, TaxRegime
from mycelium_core.services import invoice as inv
from mycelium_core.services.invoice_format import BOLLO_DICITURA, FORFETTARIO_CAUSALE
from mycelium_core.services.sdi_inbound import ParsedNotification

FEBRUARY = dt.datetime(2027, 2, 1, 10, 0, tzinfo=dt.UTC)


async def _edit_issuer(desk: Desk, **values: object) -> IssuerProfile:
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        return await inv.update_issuer_profile(
            s, org_id=desk.org, actor_id=desk.user, profile_id=desk.issuer, values=values
        )


async def _page(desk: Desk, invoice_id: uuid.UUID, now: dt.datetime = JANUARY) -> str:
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        _, pdf = await inv.render_pdf(
            s, org_id=desk.org, actor_id=desk.user, invoice_id=invoice_id, clock=lambda: now
        )
    return pdf_text(pdf)


def _causali(xml: str | None) -> list[str]:
    assert xml is not None and "<DatiGeneraliDocumento>" in xml
    return re.findall(r"<Causale>(.*?)</Causale>", xml)


# --- a draft follows the wording in force ------------------------------------


async def test_a_draft_holds_only_the_purpose_somebody_typed() -> None:
    desk = await _desk(tax_regime="RF19")
    blank = await desk.draft(JANUARY)
    typed = await desk.draft(JANUARY, purpose="Consulenza gennaio")
    assert (await desk.read(blank)).purpose is None
    assert (await desk.read(typed)).purpose == "Consulenza gennaio"
    assert _causali(await desk.xml(blank, JANUARY)) == [FORFETTARIO_CAUSALE]
    assert _causali(await desk.xml(typed, JANUARY)) == ["Consulenza gennaio", FORFETTARIO_CAUSALE]
    # The preview states them, so a screen need not read ``purpose`` for them.
    assert (await desk.preview(blank, JANUARY)).causali == [FORFETTARIO_CAUSALE]
    assert (await desk.preview(typed, JANUARY)).causali == [
        "Consulenza gennaio",
        FORFETTARIO_CAUSALE,
    ]


async def test_a_credit_note_holds_no_statutory_wording_either() -> None:
    desk = await _desk(tax_regime="RF19")
    issued = await desk.draft(JANUARY)
    await desk.send(issued, JANUARY)
    note = await desk.credit(issued, JANUARY)
    assert (await desk.read(note)).purpose is None
    await _edit_issuer(desk, statutory_causali=["Dicitura B"])
    assert _causali(await desk.xml(note, JANUARY)) == ["Dicitura B"]


async def test_a_draft_written_under_wording_a_carries_b_alone() -> None:
    desk = await _desk(tax_regime="RF19", statutory_causali=["Dicitura A"])
    draft = await desk.draft(JANUARY)
    assert _causali(await desk.xml(draft, JANUARY)) == ["Dicitura A"]
    await _edit_issuer(desk, statutory_causali=["Dicitura B"])
    assert _causali(await desk.xml(draft, JANUARY)) == ["Dicitura B"]
    page = await _page(desk, draft)
    assert page.count("Dicitura B") == 1 and "Dicitura A" not in page
    assert _causali((await desk.send(draft, JANUARY)).xml) == ["Dicitura B"]


async def test_a_draft_written_under_the_default_carries_the_override_alone() -> None:
    desk = await _desk(tax_regime="RF19")
    draft = await desk.draft(JANUARY)
    await _edit_issuer(desk, statutory_causali=["Dicitura B", "Ritenuta B"])
    assert _causali(await desk.xml(draft, JANUARY)) == ["Dicitura B", "Ritenuta B"]
    page = await _page(desk, draft)
    assert FORFETTARIO_CAUSALE not in page
    assert page.count("Dicitura B") == page.count("Ritenuta B") == 1


# --- an issued document follows nothing --------------------------------------


@pytest.mark.parametrize(
    "at_issue",
    [
        {},
        {
            "statutory_causali": ["Causale A"],
            "legal_reference": "Riferimento A",
            "stamp_duty_wording": "Bollo A",
        },
    ],
    ids=["built-in", "configured"],
)
async def test_an_issued_document_keeps_every_wording_it_was_issued_with(
    at_issue: dict[str, object],
) -> None:
    desk = await _desk(tax_regime="RF19", **at_issue)
    draft = await desk.draft(JANUARY)
    sent = await desk.send(draft, JANUARY)
    assert sent.stamp_duty == 2
    xml, page = sent.xml, await _page(desk, draft)
    causale = "Causale A" if at_issue else FORFETTARIO_CAUSALE
    bollo = "Bollo A" if at_issue else BOLLO_DICITURA
    assert page.count(causale) == page.count(bollo) == 1

    await _edit_issuer(
        desk,
        statutory_causali=["Causale B"],
        legal_reference="Riferimento B",
        stamp_duty_wording="Bollo B",
    )
    assert (await desk.read(draft)).xml == xml
    assert await _page(desk, draft, FEBRUARY) == page
    assert (await desk.preview(draft, FEBRUARY)).causali == [causale]


async def test_a_document_without_stamp_duty_records_the_wording_too() -> None:
    # So that an empty column means one thing: issued before it was recorded.
    desk = await _desk(tax_regime="RF01")
    draft = await desk.draft(JANUARY)
    assert (await desk.read(draft)).emitted_stamp_duty_wording is None
    sent = await desk.send(draft, JANUARY)
    assert sent.stamp_duty == 0
    assert sent.emitted_stamp_duty_wording == BOLLO_DICITURA


async def test_a_document_back_in_draft_follows_the_profile_again() -> None:
    desk = await _desk(tax_regime="RF19", stamp_duty_wording="Bollo A")
    refused = await desk.draft(JANUARY)
    with pytest.raises(httpx.ConnectError):
        await desk.send(refused, JANUARY, Channel(httpx.ConnectError("refused")))
    rejected = await desk.draft(JANUARY)
    sent = await desk.send(rejected, JANUARY)
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        ns = await inv.ingest_active_notification(
            s,
            org_id=desk.org,
            actor_id=desk.user,
            parsed=ParsedNotification(
                outcome="NS",
                identificativo_sdi=sent.identificativo_sdi,
                message_id="MSG-NS-1",
                file_name="IT_NS_001.xml",
                esito=None,
                raw_xml=b"<ns3:NotificaScarto/>",
            ),
        )
        assert ns is not None and ns.state is InvoiceState.rejected
        await inv.reopen_rejected(
            s,
            org_id=desk.org,
            actor_id=desk.user,
            invoice_id=rejected,
            expected_version=ns.version,
        )
    await _edit_issuer(desk, stamp_duty_wording="Bollo B")
    for invoice_id in (refused, rejected):
        row = await desk.read(invoice_id)
        assert row.state is InvoiceState.draft and row.emitted_stamp_duty_wording is None
        page = await _page(desk, invoice_id)
        assert "Bollo B" in page and "Bollo A" not in page
        again = await desk.send(invoice_id, JANUARY)
        assert again.emitted_stamp_duty_wording == "Bollo B"


# --- the tax regime is a closed set ------------------------------------------


def test_the_tax_regimes_are_the_ones_the_schema_admits() -> None:
    xsd = (
        pathlib.Path(inv.__file__).parent / "fatturapa_xsd" / "Schema_VFPA12_V1.2.3.xsd"
    ).read_text(encoding="utf-8")
    block = re.findall(
        r'<xs:simpleType name="RegimeFiscaleType">(.*?)</xs:simpleType>', xsd, re.DOTALL
    )
    admitted = re.findall(r'<xs:enumeration value="(\w+)"', block[0])
    assert admitted and [r.value for r in TaxRegime] == admitted


@pytest.mark.parametrize("regime", ["", "rf19", "RF19 ", "RF99", "garbage", None])
async def test_a_tax_regime_outside_the_schema_is_refused(regime: str | None) -> None:
    with pytest.raises(DomainError) as created:
        await _desk(tax_regime=regime)
    desk = await _desk(tax_regime="RF19")
    with pytest.raises(DomainError) as updated:
        await _edit_issuer(desk, tax_regime=regime)
    for refused in (created, updated):
        assert "tax_regime" in str(refused.value)
    assert (await _edit_issuer(desk, tax_regime="RF02")).tax_regime == "RF02"
