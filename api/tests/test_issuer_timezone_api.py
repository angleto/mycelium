"""The issuer's time zone over REST, and the dates that follow it
(docs/adr/0132, task b710ca8b).

No clock is held here: Kiritimati is 14 hours ahead of UTC and Etc/GMT+12
twelve behind, 26 hours apart, so at any instant the two are on different
calendar dates and one of them is not on the UTC one. The hours that matter
to Rome are held still in core/tests/test_invoice_issuer_dates.py.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient

from mycelium_api.main import app

AHEAD, BEHIND = "Pacific/Kiritimati", "Etc/GMT+12"


async def _owner(c: AsyncClient) -> dict[str, str]:
    a = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "testp4ssw0rd",
                "workspace_name": "Zones",
            },
        )
    ).json()
    return {
        "Authorization": f"Bearer {a['token']}",
        "X-Workspace-Id": a["workspace_id"],
        "X-Workspace-Role": "owner",
    }


async def _issuer(c: AsyncClient, h: dict[str, str], **fields: object) -> dict[str, Any]:
    r = await c.post(
        "/issuer-profiles", headers=h, json={"label": "Issuer", "legal_name": "Acme", **fields}
    )
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def test_the_zone_is_defaulted_written_and_put_back() -> None:
    async with _client() as c:
        h = await _owner(c)
        issuer = await _issuer(c, h)
        assert issuer["timezone"] == "Europe/Rome"
        assert (await _issuer(c, h, label="DE", country_code="DE"))["timezone"] == "UTC"

        url = f"/issuer-profiles/{issuer['id']}"
        moved = await c.patch(url, headers=h, json={"timezone": "Europe/Lisbon"})
        assert moved.json()["timezone"] == "Europe/Lisbon"
        # A patch that does not name it leaves it, one that empties it asks for
        # the default.
        kept = await c.patch(url, headers=h, json={"city": "Lisboa"})
        assert kept.json()["timezone"] == "Europe/Lisbon"
        for empty in ("", None):
            await c.patch(url, headers=h, json={"timezone": "Europe/Lisbon"})
            back = await c.patch(url, headers=h, json={"timezone": empty})
            assert back.json()["timezone"] == "Europe/Rome"
        assert (await c.get(url, headers=h)).json()["timezone"] == "Europe/Rome"


async def test_a_name_that_is_not_a_zone_is_refused_and_changes_nothing() -> None:
    async with _client() as c:
        h = await _owner(c)
        issuer = await _issuer(c, h)
        url = f"/issuer-profiles/{issuer['id']}"
        refused = await c.patch(url, headers=h, json={"timezone": "Europe/Atlantis"})
        assert refused.status_code == 400
        assert refused.json()["code"] == "user.timezone_invalid"
        assert (await c.get(url, headers=h)).json()["timezone"] == "Europe/Rome"
        born = await c.post(
            "/issuer-profiles",
            headers=h,
            json={"label": "X", "legal_name": "X", "timezone": "localtime"},
        )
        assert born.status_code == 400


@pytest.mark.parametrize("zone", [AHEAD, BEHIND])
async def test_the_preview_and_the_numbering_year_follow_the_zone(zone: str) -> None:
    async with _client() as c:
        h = await _owner(c)
        issuer = await _issuer(c, h, timezone=zone)
        client = await c.post(
            "/clients",
            headers=h,
            json={
                "name": "Client",
                "legal_name": "Client Srl",
                "country_code": "IT",
                "vat_number": "02223334448",
                "tax_code": "02223334448",
                "address": "Via Fonte 1",
                "postal_code": "00142",
                "city": "Roma",
                "province": "RM",
                "sdi_code": "WXYZ123",
            },
        )
        assert client.status_code == 200, client.text
        draft = (
            await c.post("/invoices", headers=h, json={"client_tag_id": client.json()["id"]})
        ).json()
        before = dt.datetime.now(ZoneInfo(zone)).date()
        shown = (await c.get(f"/invoices/{draft['id']}/preview", headers=h)).json()
        listed = (await c.get(f"/issuer-profiles/{issuer['id']}", headers=h)).json()
        after = dt.datetime.now(ZoneInfo(zone)).date()
        assert shown["date"] in {before.isoformat(), after.isoformat()}
        years = {before.year, after.year}
        assert shown["year"] in years and listed["numbering_year"] in years
