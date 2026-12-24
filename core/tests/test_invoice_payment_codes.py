"""An issued invoice goes on stating the payment method, the conditions and the
IBAN it was issued with, whatever becomes of the profiles it took them from
(docs/adr/0132 point 9, task 77a7b948).

Seen failing on 87541f12: every test here but
``test_a_draft_never_issued_still_follows_the_profiles``,
``test_a_method_of_the_documents_own_is_stated_and_can_be_changed``,
``test_a_block_removed_and_opened_again_takes_the_codes_of_that_day`` and
``test_removing_the_only_payment_datum_removes_the_block``, which hold what
must not change.
"""

from __future__ import annotations

import re
import uuid

import httpx
import pytest
from sqlalchemy import update
from test_invoice_due_date import IBAN, Recording, edit  # type: ignore[import-not-found]
from test_invoice_issuer_dates import (  # type: ignore[import-not-found]
    DECEMBER,
    JANUARY,
    Channel,
    Desk,
    _desk,
)

from mycelium_core.db import tenant_session
from mycelium_core.models.client_profile import ClientProfile
from mycelium_core.models.invoice import InvoiceState
from mycelium_core.services import invoice as inv
from mycelium_core.services.invoice_xsd import validate_fatturapa

OTHER_IBAN = "IT60X0542811101000000654321"

#: conditions, method, IBAN; None where the document has no payment block.
Said = tuple[str, str, str | None] | None


def in_xml(xml: str | None) -> Said:
    assert xml is not None
    assert validate_fatturapa(xml) == []
    if "<DatiPagamento>" not in xml:
        return None
    iban = re.findall("<IBAN>(.*?)<", xml)
    return (
        re.findall("<CondizioniPagamento>(.*?)<", xml)[0],
        re.findall("<ModalitaPagamento>(.*?)<", xml)[0],
        iban[0] if iban else None,
    )


async def said(desk: Desk, invoice_id: uuid.UUID) -> Said:
    """What the XML states, after checking that the preview and the PDF, which
    has no line for the conditions, state the same."""
    xml = in_xml(await desk.xml(invoice_id, JANUARY))
    p = await desk.preview(invoice_id, JANUARY)
    pdf = await desk.pdf_text(invoice_id, JANUARY)
    drawn = re.findall(r"(MP\d\d) - ", pdf)
    codes = (p.stated_payment_conditions_code, p.stated_payment_method_code)
    if xml is None:
        assert (drawn, codes, p.effective_iban) == ([], (None, None), None)
        return None
    assert (drawn, codes, p.effective_iban) == ([xml[1]], xml[:2], xml[2])
    assert (xml[2] or "IT") in pdf
    return xml


async def set_issuer(desk: Desk, **values: object) -> None:
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        await inv.update_issuer_profile(
            s, org_id=desk.org, actor_id=desk.user, profile_id=desk.issuer, values=values
        )


async def set_client(desk: Desk, **values: object) -> None:
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        await s.execute(
            update(ClientProfile).where(ClientProfile.tag_id == desk.client).values(**values)
        )


async def fail(desk: Desk, invoice_id: uuid.UUID) -> None:
    with pytest.raises(httpx.ConnectError):
        await desk.send(invoice_id, DECEMBER, Channel(httpx.ConnectError("refused")))


async def change_every_profile(desk: Desk) -> None:
    await set_issuer(
        desk,
        default_iban=OTHER_IBAN,
        default_payment_method_code="MP08",
        default_payment_conditions_code="TP03",
    )
    await set_client(
        desk,
        payment_iban=OTHER_IBAN,
        default_payment_method_code="MP12",
        default_payment_conditions_code="TP01",
    )


@pytest.mark.parametrize(
    ("issuer", "client", "expected"),
    [
        ({}, {}, ("TP02", "MP05", IBAN)),
        (
            {"default_payment_method_code": "MP19", "default_payment_conditions_code": "TP03"},
            {},
            ("TP03", "MP19", IBAN),
        ),
        (
            {"default_payment_method_code": "MP19"},
            {"default_payment_method_code": "MP01"},
            ("TP02", "MP01", IBAN),
        ),
    ],
)
async def test_an_issued_invoice_keeps_what_it_inherited(
    issuer: dict[str, str], client: dict[str, str], expected: Said
) -> None:
    desk = await _desk(default_iban=IBAN, **issuer)
    if client:
        await set_client(desk, **client)
    draft = await desk.draft(DECEMBER)
    sent = await desk.send(draft, DECEMBER)
    assert in_xml(sent.xml) == expected
    pdf = await desk.pdf_text(draft, JANUARY)

    await change_every_profile(desk)
    assert await said(desk, draft) == expected
    assert await desk.pdf_text(draft, JANUARY) == pdf
    row = await desk.read(draft)
    # What the person set, nothing, is not overwritten by what was inherited.
    assert (row.payment_conditions_code, row.payment_method_code) == (None, None)


async def test_an_invoice_without_payment_data_never_gets_any() -> None:
    desk = await _desk()
    draft = await desk.draft(DECEMBER)
    await desk.send(draft, DECEMBER)
    await change_every_profile(desk)
    assert await said(desk, draft) is None


async def test_a_save_after_a_failed_send_takes_nothing_from_the_profiles() -> None:
    desk = await _desk()
    draft = await desk.draft(DECEMBER)
    await fail(desk, draft)
    await change_every_profile(desk)
    # The web sends every field at each save, the empty ones too.
    await edit(
        desk,
        draft,
        notes="only the notes",
        payment_iban=None,
        payment_method_code=None,
        payment_conditions_code=None,
    )
    assert await said(desk, draft) is None


async def test_a_document_sent_again_says_what_it_said_the_first_time() -> None:
    desk = await _desk(default_iban=IBAN)
    draft = await desk.draft(DECEMBER)
    channel = Recording(httpx.ConnectError("refused"), None)
    with pytest.raises(httpx.ConnectError):
        await desk.send(draft, DECEMBER, channel)
    await change_every_profile(desk)
    await edit(desk, draft, notes="n", payment_iban=IBAN, payment_method_code=None)
    await desk.send(draft, JANUARY, channel)
    assert [in_xml(x) for x in channel.sent] == [("TP02", "MP05", IBAN)] * 2


async def test_a_rejected_invoice_reopened_keeps_them_too() -> None:
    desk = await _desk(default_iban=IBAN)
    draft = await desk.draft(DECEMBER)
    await desk.send(draft, DECEMBER)
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        await s.execute(
            update(inv.Invoice).where(inv.Invoice.id == draft).values(state=InvoiceState.rejected)
        )
    version = (await desk.read(draft)).version
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        await inv.reopen_rejected(
            s, org_id=desk.org, actor_id=desk.user, invoice_id=draft, expected_version=version
        )
    await change_every_profile(desk)
    assert await said(desk, draft) == ("TP02", "MP05", IBAN)


async def test_what_a_person_empties_is_inherited_anew_and_kept() -> None:
    desk = await _desk(default_iban=IBAN)
    draft = await desk.draft(DECEMBER)
    await edit(desk, draft, payment_method_code="MP01", payment_conditions_code="TP01")
    await fail(desk, draft)
    await set_issuer(
        desk,
        default_iban=OTHER_IBAN,
        default_payment_method_code="MP08",
        default_payment_conditions_code="TP03",
    )
    await edit(desk, draft, payment_method_code=None)
    assert await said(desk, draft) == ("TP01", "MP08", IBAN)
    await edit(desk, draft, payment_conditions_code=None, payment_iban="")
    assert await said(desk, draft) == ("TP03", "MP08", OTHER_IBAN)

    await set_issuer(
        desk,
        default_iban=IBAN,
        default_payment_method_code="MP12",
        default_payment_conditions_code="TP02",
    )
    await edit(desk, draft, notes="n", payment_method_code=None, payment_conditions_code=None)
    assert await said(desk, draft) == ("TP03", "MP08", OTHER_IBAN)


async def test_payment_data_given_after_a_failed_send_take_the_codes_of_that_day() -> None:
    desk = await _desk()
    draft = await desk.draft(DECEMBER)
    await fail(desk, draft)
    await set_issuer(desk, default_payment_method_code="MP08")
    await edit(desk, draft, payment_iban=IBAN)
    assert await said(desk, draft) == ("TP02", "MP08", IBAN)
    await set_issuer(desk, default_payment_method_code="MP12")
    await edit(desk, draft, notes="n")
    assert await said(desk, draft) == ("TP02", "MP08", IBAN)


async def test_a_block_the_terms_open_at_issue_states_the_codes_of_that_day() -> None:
    desk = await _desk(default_payment_terms_days=30, default_payment_method_code="MP08")
    draft = await desk.draft(DECEMBER)
    sent = await desk.send(draft, DECEMBER)
    assert in_xml(sent.xml) == ("TP02", "MP08", None)
    await change_every_profile(desk)
    assert await said(desk, draft) == ("TP02", "MP08", None)


async def test_a_block_removed_and_opened_again_takes_the_codes_of_that_day() -> None:
    desk = await _desk(default_payment_method_code="MP08")
    draft = await desk.draft(DECEMBER)
    await edit(desk, draft, payment_iban=IBAN)
    await fail(desk, draft)
    await edit(desk, draft, payment_iban=None)
    assert await said(desk, draft) is None
    await set_issuer(desk, default_payment_method_code="MP12")
    await edit(desk, draft, payment_iban=IBAN)
    assert await said(desk, draft) == ("TP02", "MP12", IBAN)


async def test_removing_the_only_payment_datum_removes_the_block() -> None:
    desk = await _desk()
    draft = await desk.draft(DECEMBER)
    await edit(desk, draft, payment_iban=IBAN)
    await fail(desk, draft)
    await edit(desk, draft, payment_iban=None)
    assert "<DatiPagamento>" not in await desk.xml(draft, JANUARY)


async def test_a_method_of_the_documents_own_is_stated_and_can_be_changed() -> None:
    desk = await _desk(default_iban=IBAN)
    draft = await desk.draft(DECEMBER)
    await edit(desk, draft, payment_method_code="MP01")
    await fail(desk, draft)
    await edit(desk, draft, payment_method_code="MP19", payment_conditions_code="TP01")
    assert in_xml(await desk.xml(draft, JANUARY)) == ("TP01", "MP19", IBAN)


async def test_a_draft_never_issued_still_follows_the_profiles() -> None:
    desk = await _desk(default_iban=IBAN)
    draft = await desk.draft(DECEMBER)
    await set_issuer(desk, default_payment_method_code="MP08")
    assert in_xml(await desk.xml(draft, JANUARY)) == ("TP02", "MP08", IBAN)


async def test_a_credit_note_keeps_its_own() -> None:
    desk = await _desk(default_iban=IBAN)
    draft = await desk.draft(DECEMBER)
    await desk.send(draft, DECEMBER)
    note = await desk.credit(draft, DECEMBER)
    stated = await said(desk, note)
    assert stated == ("TP02", "MP05", IBAN)
    await desk.send(note, DECEMBER)
    await change_every_profile(desk)
    assert await said(desk, note) == stated
