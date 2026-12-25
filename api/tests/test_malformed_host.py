"""A host the DNS cannot hold is a refused address on every surface that takes
one from a person (task b45f8974).

``socket.getaddrinfo`` encodes the name before it asks, and raises
``UnicodeError`` for a label that is empty or longer than 63 characters.
``outbound_http.resolve_public`` translated only ``OSError``, so the error went
past every caller. With a name that is not ASCII the MCP connection failed
earlier still: ``httpx`` refuses to write the request (``InvalidURL``, which is
not an ``HTTPError``).

Observed on d3182cdf: the four routes and the change of a webhook's address
answered 500 for every host here but the name over 253 characters, which the
resolver encodes and then does not find.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from mycelium_api.main import app

_HOSTS = {
    "an empty label": "api..example",
    "a label over 63": f"{'a' * 70}.example",
    "a name over 253": ".".join(["a" * 60] * 5),
    "an empty label, not ASCII": "b\u00fc..example",
    "a label over 63, not ASCII": f"{'\u00fc' * 70}.example",
}


def _client() -> AsyncClient:
    # The 500 is what a caller is told: let the application answer it.
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    )


async def _signup(c: AsyncClient) -> dict[str, str]:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    r = await c.post("/auth/signup", json={"email": email, "password": "pw-strong-123"})
    a = r.json()
    return {
        "Authorization": f"Bearer {a['token']}",
        "X-Workspace-Id": a["workspace_id"],
        "X-Workspace-Role": "owner",
    }


@pytest.mark.parametrize("host", _HOSTS.values(), ids=_HOSTS)
async def test_it_is_refused_as_an_address_that_does_not_resolve(host: str) -> None:
    url = f"https://{host}/v1"
    provider = {"provider": "scaleway", "base_url": url, "api_key": "k"}
    async with _client() as c:
        h = await _signup(c)
        answers = {
            "language model": await c.put("/llm-provider", headers=h, json=provider),
            "embeddings": await c.put("/embedder-provider", headers=h, json=provider),
            "webhook": await c.post(
                "/webhook-endpoints", headers=h, json={"name": "x", "url": url}
            ),
            "MCP connection": await c.post(
                "/mcp-connections", headers=h, json={"name": "x", "server_url": url}
            ),
        }
        assert {k: (r.status_code, r.json()["code"]) for k, r in answers.items()} == {
            "language model": (400, "provider.address_not_public"),
            "embeddings": (400, "provider.address_not_public"),
            "webhook": (422, "webhook_endpoint.url_invalid"),
            "MCP connection": (422, "mcp_connection.server_unreachable"),
        }
        for route in ("/llm-provider", "/embedder-provider"):
            kept = (await c.get(route, headers=h)).json()
            assert (kept["base_url"], kept["has_key"]) == (None, False), route
        for route in ("/webhook-endpoints", "/mcp-connections"):
            assert (await c.get(route, headers=h)).json() == [], route


async def test_a_webhook_already_there_keeps_its_address() -> None:
    async with _client() as c:
        h = await _signup(c)
        made = await c.post(
            "/webhook-endpoints", headers=h, json={"name": "x", "url": "https://1.1.1.1/hook"}
        )
        assert made.status_code == 200, made.text
        r = await c.patch(
            f"/webhook-endpoints/{made.json()['id']}",
            headers=h,
            json={"url": f"https://{_HOSTS['an empty label']}/hook"},
        )
        assert (r.status_code, r.json()["code"]) == (422, "webhook_endpoint.url_invalid")
        [kept] = (await c.get("/webhook-endpoints", headers=h)).json()
        assert kept["url_hint"] == made.json()["url_hint"]
