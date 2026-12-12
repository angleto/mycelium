"""Remote MCP connections over HTTP (docs/adr/0095).

The whole flow through the real router: start, the browser's trip to the fake
authorization server, the public callback, the list, the disconnect. The
outbound client is replaced through the router's published dependency; the
address check inside it is the production one.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from _fake_mcp_auth_server import SERVER_URL, FakeMcpAuthServer
from httpx import AsyncClient
from tests_helpers import StepUpTransport

from mycelium_api.main import app
from mycelium_api.routers import mcp_connections as router_mod
from mycelium_core.outbound_http import PublicOnlyTransport


@pytest.fixture
def fake() -> Iterator[FakeMcpAuthServer]:
    server = FakeMcpAuthServer(allowed_redirect_prefix="http://t/")

    async def _http() -> AsyncIterator[httpx.AsyncClient]:
        async with httpx.AsyncClient(
            transport=PublicOnlyTransport(server.transport(), resolve=server.resolver),
            timeout=5.0,
            follow_redirects=False,
        ) as client:
            yield client

    app.dependency_overrides[router_mod.mcp_http] = _http
    try:
        yield server
    finally:
        app.dependency_overrides.pop(router_mod.mcp_http, None)


@pytest.fixture(autouse=True)
def _fresh_callback_meter() -> Iterator[None]:
    router_mod._callbacks.clear()
    yield
    router_mod._callbacks.clear()


def _client() -> AsyncClient:
    return AsyncClient(transport=StepUpTransport(app), base_url="http://t")


async def _signup(c: AsyncClient) -> tuple[dict[str, str], str, str]:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    a = (
        await c.post(
            "/auth/signup",
            json={"email": email, "password": "pw-strong-123", "workspace_name": "Sources"},
        )
    ).json()
    h = {"Authorization": f"Bearer {a['token']}", "X-Workspace-Id": a["workspace_id"]}
    return h, a["workspace_id"], email


async def _callback(c: AsyncClient, fake: FakeMcpAuthServer, authorize_url: str) -> str:
    code, state = fake.consent(authorize_url)
    r = await c.get("/oauth/mcp/callback", params={"code": code, "state": state})
    assert r.status_code == 302
    location = r.headers["location"]
    assert urlsplit(location).path == "/settings/connections"
    return parse_qs(urlsplit(location).query)["mcp"][0]


async def test_connect_list_and_disconnect(fake: FakeMcpAuthServer) -> None:
    async with _client() as c:
        h, _, _ = await _signup(c)
        made = await c.post(
            "/mcp-connections", headers=h, json={"name": "Recorder", "server_url": SERVER_URL}
        )
        assert made.status_code == 200, made.text
        body = made.json()
        assert body["connection"]["status"] == "pending"
        assert body["connection"]["awaiting_consent"] is True
        q = parse_qs(urlsplit(body["authorize_url"]).query)
        assert q["redirect_uri"] == ["http://t/api/oauth/mcp/callback"]

        assert await _callback(c, fake, body["authorize_url"]) == "connected"
        listed = await c.get("/mcp-connections", headers=h)
        assert listed.status_code == 200
        [row] = listed.json()
        assert row["status"] == "active" and row["awaiting_consent"] is False
        assert row["token_endpoint_auth_method"] == "none"
        # Nothing secret leaves the server.
        text = listed.text
        for g in fake.grants:
            assert g.current_refresh not in text
            assert all(a not in text for a in g.access)
        assert "encrypted" not in text and "verifier" not in text

        gone = await c.post(f"/mcp-connections/{row['id']}/disconnect", headers=h)
        assert gone.status_code == 200
        assert gone.json()["status"] == "revoked"
        assert fake.live_grants() == []

        # Disconnected, it can be deleted, and then it is not listed.
        deleted = await c.delete(f"/mcp-connections/{row['id']}", headers=h)
        assert deleted.status_code == 204, deleted.text
        assert (await c.get("/mcp-connections", headers=h)).json() == []
        again = await c.delete(f"/mcp-connections/{row['id']}", headers=h)
        assert again.status_code == 404


async def test_a_live_connection_is_not_deleted(fake: FakeMcpAuthServer) -> None:
    async with _client() as c:
        h, _, _ = await _signup(c)
        made = await c.post(
            "/mcp-connections", headers=h, json={"name": "Recorder", "server_url": SERVER_URL}
        )
        assert await _callback(c, fake, made.json()["authorize_url"]) == "connected"
        cid = made.json()["connection"]["id"]
        refused = await c.delete(f"/mcp-connections/{cid}", headers=h)
        assert refused.status_code == 409
        assert refused.json()["code"] == "mcp_connection.not_disconnected"


async def test_the_callback_is_single_use_and_says_nothing_more(fake: FakeMcpAuthServer) -> None:
    async with _client() as c:
        h, _, _ = await _signup(c)
        made = (
            await c.post(
                "/mcp-connections", headers=h, json={"name": "R", "server_url": SERVER_URL}
            )
        ).json()
        code, state = fake.consent(made["authorize_url"])
        first = await c.get("/oauth/mcp/callback", params={"code": code, "state": state})
        again = await c.get("/oauth/mcp/callback", params={"code": code, "state": state})
        forged = await c.get("/oauth/mcp/callback", params={"code": code, "state": "x.y"})
        empty = await c.get("/oauth/mcp/callback")
        outcomes = [
            parse_qs(urlsplit(r.headers["location"]).query)["mcp"][0]
            for r in (first, again, forged, empty)
        ]
        assert outcomes == ["connected", "invalid", "invalid", "invalid"]
        for r in (first, again, forged, empty):
            assert code not in r.headers["location"] and state not in r.headers["location"]


async def test_a_teammate_gets_not_found(fake: FakeMcpAuthServer) -> None:
    async with _client() as c:
        owner_h, ws, _ = await _signup(c)
        guest_h, _, guest_email = await _signup(c)
        added = await c.post(
            "/workspaces/me/members",
            headers={**owner_h, "X-Workspace-Role": "owner"},
            json={"email": guest_email, "role": "member"},
        )
        assert added.status_code == 200, added.text
        guest_h = {**guest_h, "X-Workspace-Id": ws}
        made = (
            await c.post(
                "/mcp-connections", headers=guest_h, json={"name": "R", "server_url": SERVER_URL}
            )
        ).json()
        cid = made["connection"]["id"]
        assert (await c.get(f"/mcp-connections/{cid}", headers=owner_h)).status_code == 404
        r = await c.post(f"/mcp-connections/{cid}/disconnect", headers=owner_h)
        assert r.status_code == 404
        assert r.json()["code"] == "mcp_connection.not_found"
        assert (await c.get("/mcp-connections", headers=owner_h)).json() == []
        assert (await c.get(f"/mcp-connections/{cid}", headers=guest_h)).status_code == 200


async def test_an_unusable_server_is_one_answer(fake: FakeMcpAuthServer) -> None:
    async with _client() as c:
        h, _, _ = await _signup(c)
        for url in ("https://evil.example.com/mcp", "https://127.0.0.1/mcp"):
            r = await c.post("/mcp-connections", headers=h, json={"name": "R", "server_url": url})
            assert r.status_code == 422
            assert r.json()["code"] == "mcp_connection.server_unreachable"
            assert "10.0.0.7" not in r.text and "127.0.0.1" not in r.json()["detail"]
        r = await c.post(
            "/mcp-connections", headers=h, json={"name": "R", "server_url": "http://x.test/mcp"}
        )
        assert r.json()["code"] == "mcp_connection.server_url_invalid"
        assert fake.requests == []


async def test_the_callback_is_metered_per_origin(fake: FakeMcpAuthServer) -> None:
    async with _client() as c:
        for _ in range(router_mod.CALLBACKS_PER_ORIGIN):
            r = await c.get("/oauth/mcp/callback", params={"state": "x.y"})
            assert "mcp=invalid" in r.headers["location"]
        r = await c.get("/oauth/mcp/callback", params={"state": "x.y"})
        assert "mcp=busy" in r.headers["location"]
