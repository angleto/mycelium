"""Workspace webhooks over HTTP (ADR-0090).

``/webhook-endpoints``: the lifecycle, that a URL is never sent back beyond
scheme and host, that an invoice endpoint is not reachable here, and that only
a person (no agent token) configures where workspace data goes.
"""

from __future__ import annotations

import uuid

from httpx import AsyncClient
from tests_helpers import StepUpTransport

from mycelium_api.main import app


def _client() -> AsyncClient:
    return AsyncClient(transport=StepUpTransport(app), base_url="http://t")


async def _owner(c: AsyncClient) -> dict[str, str]:
    a = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "W",
            },
        )
    ).json()
    return {
        "Authorization": f"Bearer {a['token']}",
        "X-Workspace-Id": a["workspace_id"],
        "X-Workspace-Role": "owner",
    }


async def test_lifecycle_and_the_url_is_never_sent_back() -> None:
    async with _client() as c:
        h = await _owner(c)
        url = "https://1.1.1.1/trigger/closed/with/key/SECRETKEY"
        r = await c.post(
            "/webhook-endpoints",
            headers=h,
            json={"name": "IFTTT", "url": url, "event_types": ["task.closed"]},
        )
        assert r.status_code == 200, r.text
        made = r.json()
        assert made["secret"].startswith("whsec_")
        assert made["scope"] == "workspace" and made["issuer_profile_id"] is None
        assert made["url_hint"] == "https://1.1.1.1/…"
        assert "SECRETKEY" not in r.text

        listed = await c.get("/webhook-endpoints", headers=h)
        assert [e["id"] for e in listed.json()] == [made["id"]]
        assert "SECRETKEY" not in listed.text and "secret" not in listed.json()[0]

        types = (await c.get("/webhook-endpoints/event-types", headers=h)).json()
        assert "task.closed" in types and "invoice.transmitted" not in types

        r = await c.patch(
            f"/webhook-endpoints/{made['id']}",
            headers=h,
            json={"event_types": ["task.closed", "task.created"]},
        )
        assert r.status_code == 200 and r.json()["event_types"] == ["task.closed", "task.created"]
        r = await c.post(f"/webhook-endpoints/{made['id']}/rotate-secret", headers=h)
        assert r.status_code == 200 and r.json()["secret"] != made["secret"]
        assert (await c.get(f"/webhook-endpoints/{made['id']}/deliveries", headers=h)).json() == []
        assert (await c.delete(f"/webhook-endpoints/{made['id']}", headers=h)).status_code == 204
        assert (
            await c.delete(f"/webhook-endpoints/{made['id']}?hard=true", headers=h)
        ).status_code == 204
        assert (await c.get("/webhook-endpoints", headers=h)).json() == []


async def test_an_invoice_event_or_a_bad_url_is_refused() -> None:
    async with _client() as c:
        h = await _owner(c)
        r = await c.post(
            "/webhook-endpoints",
            headers=h,
            json={"name": "x", "url": "https://1.1.1.1/a", "event_types": ["invoice.accepted"]},
        )
        assert r.status_code == 422 and r.json()["code"] == "webhook_endpoint.event_type_invalid"
        r = await c.post(
            "/webhook-endpoints", headers=h, json={"name": "x", "url": "http://1.1.1.1/a"}
        )
        assert r.status_code == 422 and r.json()["code"] == "webhook_endpoint.url_invalid"


async def test_an_invoice_endpoint_is_not_reachable_from_the_workspace_routes() -> None:
    async with _client() as c:
        h = await _owner(c)
        profile = (
            await c.post(
                "/issuer-profiles",
                headers=h,
                json={
                    "label": "P",
                    "legal_name": "Acme Srl",
                    "vat_number": "01234567890",
                    "address": "Via Roma 1",
                    "postal_code": "00100",
                    "city": "Roma",
                },
            )
        ).json()
        inv = (
            await c.post(
                f"/issuer-profiles/{profile['id']}/webhook-endpoints",
                headers=h,
                json={"name": "fiscal", "url": "https://1.1.1.1/fiscal"},
            )
        ).json()
        assert inv["scope"] == "invoices"
        assert (await c.get("/webhook-endpoints", headers=h)).json() == []
        r = await c.patch(f"/webhook-endpoints/{inv['id']}", headers=h, json={"name": "z"})
        assert r.status_code == 404


async def test_an_agent_token_cannot_configure_workspace_webhooks() -> None:
    async with _client() as c:
        h = await _owner(c)
        created = await c.post(
            "/ai-assistants",
            headers=h,
            json={
                "label": "Ext",
                "handle": f"e{uuid.uuid4().hex[:8]}",
                "scope": ["notes:write", "tasks:write"],
            },
        )
        assert created.status_code in (200, 201), created.text
        agent = {
            "Authorization": f"Bearer {created.json()['raw_secret']}",
            "X-Workspace-Id": h["X-Workspace-Id"],
        }
        r = await c.post(
            "/webhook-endpoints", headers=agent, json={"name": "n", "url": "https://1.1.1.1/x"}
        )
        assert r.status_code == 403
        assert (await c.get("/webhook-endpoints", headers=agent)).status_code == 403
