"""The MCP tools that edit and delete a draft invoice (task 4553ce43).

Before them an agent could add a line and nothing else: correcting a draft
meant asking a person to open the web app. Each tool is checked for what it
changes, and for the two refusals that protect somebody else's work: a stale
version, and a document that is no longer a draft.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from tests_helpers import stdio_agent

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import ConflictError, DomainError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import invoice as invoice_svc
from mycelium_core.services.auth import signup
from mycelium_core.services.taxonomy import ClientInput, create_client
from mycelium_mcp.server import (
    add_invoice_line,
    create_invoice,
    delete_invoice_draft,
    delete_invoice_line,
    get_invoice,
    list_invoice_lines,
    set_issuer_profile,
    transmit_invoice,
    update_invoice,
    update_invoice_line,
)


async def _draft_with_line() -> tuple[str, str, dict[str, Any], dict[str, Any], str]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="MCP draft edits",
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
    assert r.token is not None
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
    d = await create_invoice(token=token, org_id=org, client_tag_id=str(client_id))
    line = await add_invoice_line(
        token=token,
        org_id=org,
        invoice_id=d["id"],
        expected_version=d["version"],
        description="svc",
        unit_price=100.0,
    )
    return token, org, d, line, str(r.user_id)


async def test_update_invoice_sets_and_clears_header_fields() -> None:
    token, org, d, line, user = await _draft_with_line()
    v = line["invoice_version"]
    out = await update_invoice(
        token=token,
        org_id=org,
        invoice_id=d["id"],
        expected_version=v,
        changes={"notes": "rivisto", "payment_due_date": "2027-01-31"},
    )
    assert out["version"] == v + 1
    # A date set is a choice (docs/adr/0132): kept over the payment terms, and
    # by an edit that does not name it.
    out = await update_invoice(
        token=token,
        org_id=org,
        invoice_id=d["id"],
        expected_version=out["version"],
        changes={"payment_terms_days": 30},
    )
    assert (out["payment_due_date"], out["payment_due_date_from_terms"]) == ("2027-01-31", False)
    assert out["stated_terms_days"] is None
    # A key present with null clears it; a key left out is kept.
    out = await update_invoice(
        token=token,
        org_id=org,
        invoice_id=d["id"],
        expected_version=out["version"],
        changes={"payment_due_date": None},
    )
    assert out["version"] == v + 3
    # And cleared, the terms give it: shown as computed, and not stored.
    assert out["payment_due_date_from_terms"] is True
    assert out["payment_due_date"] == out["computed_payment_due_date"] is not None
    assert out["stated_terms_days"] == 30
    codes = (out["stated_payment_conditions_code"], out["stated_payment_method_code"])
    assert codes == ("TP02", "MP05")
    read = await get_invoice(token=token, org_id=org, invoice_id=d["id"])
    assert read["payment_due_date"] == out["payment_due_date"]
    async with tenant_session(org, user) as s:
        stored = await invoice_svc.get_invoice(
            s, org_id=uuid.UUID(org), actor_id=uuid.UUID(user), invoice_id=uuid.UUID(d["id"])
        )
        assert stored.notes == "rivisto"
        assert stored.payment_due_date is None


async def test_update_invoice_refuses_a_field_it_does_not_know() -> None:
    token, org, d, line, _user = await _draft_with_line()
    # client_tag_id is frozen on a draft, and a typo must not look saved.
    for changes in ({"client_tag_id": str(uuid.uuid4())}, {"note": "typo"}):
        with pytest.raises(DomainError) as e:
            await update_invoice(
                token=token,
                org_id=org,
                invoice_id=d["id"],
                expected_version=line["invoice_version"],
                changes=changes,
            )
        assert e.value.code == MessageCode.DOMAIN_ERROR
    again = await get_invoice(token=token, org_id=org, invoice_id=d["id"])
    assert again["version"] == line["invoice_version"]


async def test_update_invoice_line_rewrites_the_line_and_the_total() -> None:
    token, org, d, line, _user = await _draft_with_line()
    out = await update_invoice_line(
        token=token,
        org_id=org,
        invoice_id=d["id"],
        line_id=line["id"],
        expected_version=line["invoice_version"],
        description="svc rivisto",
        unit_price=50.0,
        quantity=3.0,
    )
    assert out["invoice_version"] == line["invoice_version"] + 1
    assert out["description"] == "svc rivisto"
    assert out["quantity"] == "3.0000" and out["unit_price"] == "50.0000"
    inv = await get_invoice(token=token, org_id=org, invoice_id=d["id"])
    assert inv["version"] == out["invoice_version"]
    taxable_before_vat = 150
    assert float(inv["total"]) > taxable_before_vat


async def test_delete_invoice_line_returns_the_invoice_it_left() -> None:
    token, org, d, line, _user = await _draft_with_line()
    out = await delete_invoice_line(
        token=token,
        org_id=org,
        invoice_id=d["id"],
        line_id=line["id"],
        expected_version=line["invoice_version"],
    )
    assert out["version"] == line["invoice_version"] + 1
    assert float(out["total"]) == 0
    assert await list_invoice_lines(token=token, org_id=org, invoice_id=d["id"]) == []


async def test_a_stale_version_changes_nothing_on_any_of_the_four() -> None:
    token, org, d, line, _user = await _draft_with_line()
    stale = line["invoice_version"]
    # Somebody else writes first.
    await update_invoice(
        token=token, org_id=org, invoice_id=d["id"], expected_version=stale, changes={"notes": "x"}
    )
    calls = [
        update_invoice(
            token=token,
            org_id=org,
            invoice_id=d["id"],
            expected_version=stale,
            changes={"notes": "lost"},
        ),
        update_invoice_line(
            token=token,
            org_id=org,
            invoice_id=d["id"],
            line_id=line["id"],
            expected_version=stale,
            description="lost",
            unit_price=1.0,
        ),
        delete_invoice_line(
            token=token,
            org_id=org,
            invoice_id=d["id"],
            line_id=line["id"],
            expected_version=stale,
        ),
        delete_invoice_draft(token=token, org_id=org, invoice_id=d["id"], expected_version=stale),
    ]
    for call in calls:
        with pytest.raises(ConflictError) as e:
            await call
        assert e.value.code == MessageCode.CONFLICT_STALE_VERSION
        assert e.value.params["current_version"] == stale + 1
    inv = await get_invoice(token=token, org_id=org, invoice_id=d["id"])
    assert inv["version"] == stale + 1
    lines = await list_invoice_lines(token=token, org_id=org, invoice_id=d["id"])
    assert [ln["description"] for ln in lines] == ["svc"]


async def test_a_transmitted_invoice_is_refused_as_not_a_draft() -> None:
    token, org, d, line, _user = await _draft_with_line()
    tx = await transmit_invoice(
        token=token, org_id=org, invoice_id=d["id"], expected_version=line["invoice_version"]
    )
    with pytest.raises(ConflictError) as e:
        await delete_invoice_draft(
            token=token, org_id=org, invoice_id=d["id"], expected_version=tx["version"]
        )
    assert e.value.code == MessageCode.INVOICE_NOT_DRAFT
    with pytest.raises(ConflictError) as e:
        await update_invoice_line(
            token=token,
            org_id=org,
            invoice_id=d["id"],
            line_id=line["id"],
            expected_version=tx["version"],
            description="after",
            unit_price=1.0,
        )
    assert e.value.code == MessageCode.INVOICE_NOT_DRAFT


async def test_delete_invoice_draft_removes_it() -> None:
    token, org, d, line, _user = await _draft_with_line()
    out = await delete_invoice_draft(
        token=token, org_id=org, invoice_id=d["id"], expected_version=line["invoice_version"]
    )
    assert out == {"id": d["id"], "deleted": True}
    with pytest.raises(NotFoundError):
        await get_invoice(token=token, org_id=org, invoice_id=d["id"])
