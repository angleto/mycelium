"""F7 MCP co-equality (DB-backed): invoicing tools reuse the same
service layer as REST (docs/adr/0001)."""

from __future__ import annotations

import uuid

import pytest
from tests_helpers import stdio_agent

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import DomainError
from mycelium_core.services.auth import signup
from mycelium_core.services.taxonomy import ClientInput, create_client
from mycelium_mcp.server import (
    add_invoice_line,
    create_invoice,
    invoice_credit_note,
    list_issuer_profiles,
    set_issuer_profile,
    transmit_invoice,
)


async def test_mcp_invoicing() -> None:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="MCP7",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        client = await create_client(
            s,
            org_id=r.org_id,
            actor_id=r.user_id,
            name="Cli",
            profile=ClientInput(
                legal_name="Cli",
                country_code="IT",
                vat_number="01234567890",
                sdi_code="0000000",
                address="Via Milano 2",
                postal_code="20100",
                city="Milano",
            ),
        )
        client_id = client.id
    token, org = r.token, str(r.org_id)
    await stdio_agent(token, org)

    await set_issuer_profile(
        token=token,
        org_id=org,
        legal_name="Acme",
        vat_number="09876543210",
        address="Via X 1",
        postal_code="00100",
        city="Roma",
    )
    # The zone the dates of its invoices are read in: Italy's by default,
    # written when named, left alone when not (docs/adr/0132).
    profile = {"token": token, "org_id": org, "legal_name": "Acme", "vat_number": "09876543210"}
    address = {"address": "Via X 1", "postal_code": "00100", "city": "Roma"}
    assert (await set_issuer_profile(**profile, **address))["timezone"] == "Europe/Rome"
    moved = await set_issuer_profile(**profile, **address, timezone="Europe/Lisbon")
    assert moved["timezone"] == "Europe/Lisbon"
    assert (await set_issuer_profile(**profile, **address))["timezone"] == "Europe/Lisbon"
    d = await create_invoice(token=token, org_id=org, client_tag_id=str(client_id))
    added = await add_invoice_line(
        token=token,
        org_id=org,
        invoice_id=d["id"],
        expected_version=d["version"],
        description="svc",
        unit_price=100.0,
    )
    # The write returns the version it produced, for the agent's next write.
    assert added["invoice_version"] == d["version"] + 1
    tx = await transmit_invoice(
        token=token, org_id=org, invoice_id=d["id"], expected_version=added["invoice_version"]
    )
    assert tx["number"] == 1 and tx["state"] == "transmitted"

    note = await invoice_credit_note(token=token, org_id=org, parent_invoice_id=d["id"])
    assert note["document_type"] == "TD04"


async def test_mcp_issuer_statutory_wordings_round_trip() -> None:
    from mycelium_core.services.invoice_format import (
        BOLLO_DICITURA,
        FORFETTARIO_CAUSALE,
        FORFETTARIO_RIFERIMENTO_NORMATIVO,
    )

    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="MCP-WORDING",
        )
    token, org = r.token, str(r.org_id)
    await stdio_agent(token, org)

    base = {
        "token": token,
        "org_id": org,
        "legal_name": "Studio Rossi",
        "vat_number": "09876543210",
        "address": "Via X 1",
        "postal_code": "00100",
        "city": "Roma",
    }
    iva = "Operazione senza IVA ex art. 234 c.1 lett. a) D.Lgs. 117/2026"
    ritenuta = "Compenso non soggetto a ritenuta ex art. 235 c.4 D.Lgs. 117/2026"
    ref = "Art. 234 D.Lgs. 117/2026"
    bollo = "Bollo assolto virtualmente (override)"

    created = await set_issuer_profile(
        **base,
        tax_regime="RF19",
        legal_reference=ref,
        statutory_causali=[iva, ritenuta],
        stamp_duty_wording=bollo,
    )
    assert created["tax_regime"] == "RF19"
    assert created["statutory_causali"] == [iva, ritenuta]
    assert created["effective_statutory_causali"] == [iva, ritenuta]
    assert created["legal_reference"] == ref
    assert created["effective_legal_reference"] == ref
    assert created["stamp_duty_wording"] == bollo
    assert created["effective_stamp_duty_wording"] == bollo

    # Omitting wording args leaves them intact.
    untouched = await set_issuer_profile(**base)
    assert untouched["statutory_causali"] == [iva, ritenuta]
    assert untouched["legal_reference"] == ref
    assert untouched["stamp_duty_wording"] == bollo

    listed = await list_issuer_profiles(token=token, org_id=org)
    assert listed[0]["effective_statutory_causali"] == [iva, ritenuta]
    assert listed[0]["effective_legal_reference"] == ref
    assert listed[0]["effective_stamp_duty_wording"] == bollo

    # Empty list / empty string clears overrides back to 2027 defaults.
    cleared = await set_issuer_profile(
        **base,
        legal_reference="",
        statutory_causali=[],
        stamp_duty_wording="",
    )
    assert cleared["statutory_causali"] is None
    assert cleared["legal_reference"] is None
    assert cleared["stamp_duty_wording"] is None
    assert cleared["effective_statutory_causali"] == [FORFETTARIO_CAUSALE]
    assert cleared["effective_legal_reference"] == FORFETTARIO_RIFERIMENTO_NORMATIVO
    assert cleared["effective_stamp_duty_wording"] == BOLLO_DICITURA

    # A regime outside the schema's list is refused, on the profile that exists
    # and on a first one, where an empty string used to become RF01.
    for regime in ("", "rf19", "RF19 ", "RF99", "garbage"):
        with pytest.raises(DomainError) as refused:
            await set_issuer_profile(**base, tax_regime=regime)
        assert "tax_regime" in str(refused.value)
    assert (await list_issuer_profiles(token=token, org_id=org))[0]["tax_regime"] == "RF19"
    async with admin_session() as s:
        fresh = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="MCP-REGIME",
        )
    await stdio_agent(fresh.token, str(fresh.org_id))
    first = {**base, "token": fresh.token, "org_id": str(fresh.org_id)}
    with pytest.raises(DomainError):
        await set_issuer_profile(**first, tax_regime="")
    assert await list_issuer_profiles(token=fresh.token, org_id=str(fresh.org_id)) == []
    assert (await set_issuer_profile(**first))["tax_regime"] == "RF01"
