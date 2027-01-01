"""What a document says when the issuer's statutory wordings change around it
(docs/adr/0054 points 2 and 6, task 2f46331f).

Seen failing on 80610c399, the commit before the fix:

* a draft written under one wording and read under another carried both, in the
  XML and on the PDF, because creating it had copied the first wording into
  ``purpose`` (the three ``*_carries_*_alone`` tests);
* the stamp-duty wording of an issued document followed the profile
  (``test_an_issued_document_keeps_every_wording_it_was_issued_with``);
* any string of up to four characters was stored as a tax regime.

Seen failing on 8b599d0f2, the first version of the fix, in all six cases:
``test_a_document_back_in_draft_drops_the_copy_a_release_wrote``. A document
written by a release that copied the wording, and back in draft afterwards,
stated the copy beside the wording in force.
"""

from __future__ import annotations

import datetime as dt
import pathlib
import re
import uuid
from collections.abc import Awaitable, Callable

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
from mycelium_core.models.invoice import Invoice, InvoiceState, IssuerProfile, TaxRegime
from mycelium_core.services import invoice as inv
from mycelium_core.services.invoice_format import BOLLO_DICITURA, FORFETTARIO_CAUSALE
from mycelium_core.services.sdi_inbound import ParsedNotification

FEBRUARY = dt.datetime(2027, 2, 1, 10, 0, tzinfo=dt.UTC)

#: The two built-in wordings a release copied into ``purpose``, as they wrote
#: them: written out, so that changing the default does not change the history.
LEGACY = (
    "Operazione effettuata in regime forfettario ai sensi dell'articolo 1, "
    "commi da 54 a 89, della Legge n. 190/2014 e successive modificazioni"
)
CURRENT = (
    "Operazione effettuata in regime forfetario ai sensi degli artt. 232-243 "
    "del D.Lgs. 19 giugno 2026, n. 117, senza applicazione dell'IVA ai sensi "
    "dell'art. 234, comma 1, lett. a)"
)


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


async def _draft_with_a_note(desk: Desk, purpose: str) -> uuid.UUID:
    draft = await desk.draft(JANUARY, purpose=purpose)
    version = (await desk.read(draft)).version
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        await inv.update_draft(
            s,
            org_id=desk.org,
            actor_id=desk.user,
            invoice_id=draft,
            expected_version=version,
            values={"notes": "Nota unica"},
        )
    return draft


async def _send_and_reject(desk: Desk, invoice_id: uuid.UUID) -> Invoice:
    sent = await desk.send(invoice_id, JANUARY)
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        rejected = await inv.ingest_active_notification(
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
    assert rejected is not None and rejected.state is InvoiceState.rejected
    return rejected


async def _reject_and_reopen(desk: Desk, invoice_id: uuid.UUID) -> None:
    rejected = await _send_and_reject(desk, invoice_id)
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        await inv.reopen_rejected(
            s,
            org_id=desk.org,
            actor_id=desk.user,
            invoice_id=invoice_id,
            expected_version=rejected.version,
        )


async def _fail_to_dispatch(desk: Desk, invoice_id: uuid.UUID) -> None:
    with pytest.raises(httpx.ConnectError):
        await desk.send(invoice_id, JANUARY, Channel(httpx.ConnectError("refused")))


#: The two doors through which an issued document becomes a draft again.
BACK_TO_DRAFT = pytest.mark.parametrize(
    "back_to_draft", [_reject_and_reopen, _fail_to_dispatch], ids=["reopened", "not dispatched"]
)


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
    # So that it does not depend on an amount, and no issued row is left empty.
    desk = await _desk(tax_regime="RF01")
    draft = await desk.draft(JANUARY)
    assert (await desk.read(draft)).emitted_stamp_duty_wording is None
    sent = await desk.send(draft, JANUARY)
    assert sent.stamp_duty == 0
    assert sent.emitted_stamp_duty_wording == BOLLO_DICITURA


async def test_a_document_back_in_draft_follows_the_profile_again() -> None:
    desk = await _desk(tax_regime="RF19", stamp_duty_wording="Bollo A")
    refused = await desk.draft(JANUARY)
    await _fail_to_dispatch(desk, refused)
    rejected = await desk.draft(JANUARY)
    await _reject_and_reopen(desk, rejected)
    await _edit_issuer(desk, stamp_duty_wording="Bollo B")
    for invoice_id in (refused, rejected):
        row = await desk.read(invoice_id)
        assert row.state is InvoiceState.draft and row.emitted_stamp_duty_wording is None
        page = await _page(desk, invoice_id)
        assert "Bollo B" in page and "Bollo A" not in page
        again = await desk.send(invoice_id, JANUARY)
        assert again.emitted_stamp_duty_wording == "Bollo B"


@BACK_TO_DRAFT
@pytest.mark.parametrize(
    ("configured", "copy"),
    [(None, LEGACY), (None, CURRENT), (["Dicitura A", "Ritenuta A"], "Dicitura A")],
    ids=["L. 190/2014", "D.Lgs. 117/2026", "configured"],
)
async def test_a_document_back_in_draft_drops_the_copy_a_release_wrote(
    back_to_draft: Callable[[Desk, uuid.UUID], Awaitable[None]],
    configured: list[str] | None,
    copy: str,
) -> None:
    desk = await _desk(tax_regime="RF19", statutory_causali=configured)
    # What creating the draft used to leave in ``purpose``.
    draft = await _draft_with_a_note(desk, copy)
    await back_to_draft(desk, draft)
    row = await desk.read(draft)
    assert row.state is InvoiceState.draft and row.purpose is None
    in_force = configured or [FORFETTARIO_CAUSALE]
    assert _causali(await desk.xml(draft, JANUARY)) == ["Nota unica", *in_force]

    await _edit_issuer(desk, statutory_causali=["Dicitura B"])
    page = await _page(desk, draft)
    assert page.count("Dicitura B") == page.count("Nota unica") == 1 and copy not in page
    assert _causali((await desk.send(draft, JANUARY)).xml) == ["Nota unica", "Dicitura B"]


@BACK_TO_DRAFT
async def test_a_document_back_in_draft_keeps_what_somebody_typed(
    back_to_draft: Callable[[Desk, uuid.UUID], Awaitable[None]],
) -> None:
    desk = await _desk(tax_regime="RF19", statutory_causali=["Dicitura A", "Ritenuta A"])
    # The second wording was never copied by a release, nor words around one.
    for typed in ("Consulenza gennaio", "Ritenuta A", f"{LEGACY}."):
        draft = await desk.draft(JANUARY, purpose=typed)
        await back_to_draft(desk, draft)
        assert (await desk.read(draft)).purpose == typed


async def test_a_rejected_document_keeps_the_copy_while_it_has_its_xml() -> None:
    # The frozen XML is split into causali and notes by what ``purpose`` says
    # comes first: without it the notes are printed a second time.
    desk = await _desk(tax_regime="RF19")
    draft = await _draft_with_a_note(desk, LEGACY)
    rejected = await _send_and_reject(desk, draft)
    assert rejected.purpose == LEGACY and rejected.xml is not None
    assert (await desk.preview(draft, JANUARY)).causali == [LEGACY, FORFETTARIO_CAUSALE]
    page = await _page(desk, draft)
    assert page.count("Nota unica") == page.count(LEGACY) == 1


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
