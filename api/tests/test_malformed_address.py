"""An address written wrong is refused as an address, never with an internal
error (task d5fb8bda): a port no socket has, a bracket out of place, an
``xn--`` label that decodes to nothing.

``test_malformed_host.py`` is about names that are well written and that the
DNS cannot hold. Here the address itself cannot be read, or can be read and no
request can be made of it.

The resolver answers every name under ``.example``. With the system's one, an
``xn--`` name does not resolve and a webhook is refused for that reason alone,
which hid that it was accepted wherever the name does resolve.

Observed on d87ee7608:
- webhooks, create and update, both scopes: 500 for every port but 0 and for
  every bracket but ``[v1.a]``; port 0 and the ``xn--`` names were saved, with
  no delivery ever possible;
- MCP connections: 500 for the ``xn--`` names;
- a remote's metadata: 500 for ``resource_metadata`` with a port out of range
  or an ``xn--`` name and for ``xn--ls8h`` in ``authorization_servers`` and
  ``registration_endpoint``; a token or revocation endpoint nobody can call was
  saved; 500 for a stored member longer than its column.
"""

from __future__ import annotations

import socket
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from _fake_mcp_auth_server import AUTH_HOST, MCP_HOST, SERVER_URL, FakeMcpAuthServer
from httpx import ASGITransport, AsyncClient

from mycelium_api.main import app
from mycelium_api.routers import mcp_connections as router_mod
from mycelium_core.outbound_http import PublicOnlyTransport
from mycelium_core.services import mcp_connections as svc

_PORTS = (":99999", ":65536", ":abc", ":-1", ":+80", ":\u0664\u0664\u0663", ":0")
_BAD_PORTS = [f"https://{host}{port}/x" for port in _PORTS for host in ("1.1.1.1", "a.example")]
_BAD_BRACKETS = [
    "https://[::g]/x",
    "https://[::1/x",
    "https://::1]/x",
    "https://[]/x",
    "https://[v1.a]/x",
]
# The first three are the task's. The last decodes to an emoji: a registered
# kind of name, which a browser opens and httpx does not.
_BAD_NAMES = [
    f"https://{label}.example/x" for label in ("xn--a", "xn--", "xn--99999999", "xn--ls8h")
]
_NO_HOST = ["https:///x", "https://:80/x", "https://user@/x", "https:x", "/x"]
_UNUSABLE = [*_BAD_PORTS, *_BAD_BRACKETS, *_BAD_NAMES, *_NO_HOST]

_INVALID = (422, "webhook_endpoint.url_invalid")
_UNREACHABLE = (422, "mcp_connection.server_unreachable")


@pytest.fixture(autouse=True)
def _every_example_name_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    real = socket.getaddrinfo

    def lookup(host: Any, port: Any, *rest: Any, **kw: Any) -> Any:
        if not (isinstance(host, str) and host.endswith(".example")):
            return real(host, port, *rest, **kw)  # the database's
        host.encode("idna")  # what the system's one does first, and may refuse
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", port))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)


@pytest.fixture
def many_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    """One person tries every address: a wrongly accepted one must show as
    accepted, not use up the consents they may have open."""
    monkeypatch.setattr(svc, "MAX_PENDING_PER_PERSON", 1000)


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
    yield server
    app.dependency_overrides.pop(router_mod.mcp_http, None)


def _client() -> AsyncClient:
    # The 500 is what a caller is told: let the application answer it.
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    )


async def _signup(c: AsyncClient) -> dict[str, str]:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    a = (await c.post("/auth/signup", json={"email": email, "password": "pw-strong-123"})).json()
    return {
        "Authorization": f"Bearer {a['token']}",
        "X-Workspace-Id": a["workspace_id"],
        "X-Workspace-Role": "owner",
    }


def _answer(r: httpx.Response) -> tuple[int, str | None]:
    return r.status_code, r.json().get("code")


# --- webhooks -------------------------------------------------------------------------


@pytest.mark.parametrize("scope", ["workspace", "issuer"])
async def test_a_webhook_is_refused_and_the_list_stays(scope: str) -> None:
    async with _client() as c:
        h = await _signup(c)
        route = "/webhook-endpoints"
        if scope == "issuer":
            profile = {
                "label": "P",
                "legal_name": "Acme Srl",
                "vat_number": "01234567890",
                "address": "Via Roma 1",
                "postal_code": "00100",
                "city": "Roma",
            }
            made = await c.post("/issuer-profiles", headers=h, json=profile)
            route = f"/issuer-profiles/{made.json()['id']}/webhook-endpoints"
        kept = await c.post(route, headers=h, json={"name": "k", "url": "https://a.example/hook"})
        assert kept.status_code == 200, kept.text
        before = (await c.get(route, headers=h)).json()
        assert len(before) == 1

        created = {
            url: _answer(await c.post(route, headers=h, json={"name": "x", "url": url}))
            for url in _UNUSABLE
        }
        assert created == dict.fromkeys(_UNUSABLE, _INVALID)
        assert (await c.get(route, headers=h)).json() == before

        one = f"{route}/{kept.json()['id']}"
        updated = {
            url: _answer(await c.patch(one, headers=h, json={"url": url})) for url in _UNUSABLE
        }
        assert updated == dict.fromkeys(_UNUSABLE, _INVALID)
        assert (await c.get(route, headers=h)).json() == before


async def test_an_empty_port_is_the_default_one() -> None:
    async with _client() as c:
        h = await _signup(c)
        r = await c.post(
            "/webhook-endpoints", headers=h, json={"name": "x", "url": "https://a.example:/hook"}
        )
        assert r.status_code == 200, r.text


# --- MCP connections ----------------------------------------------------------------


async def test_a_connection_is_refused_and_nothing_is_saved(
    fake: FakeMcpAuthServer, many_pending: None
) -> None:
    unreadable = (422, "mcp_connection.server_url_invalid")
    expected = {
        # A shape the form refuses, except where only the client that sends
        # it finds out: port 0, a bracket ``urlsplit`` admits, the names.
        url: _UNREACHABLE if url in _BAD_NAMES or ":0/" in url or "[v1.a]" in url else unreadable
        for url in _UNUSABLE
    }
    async with _client() as c:
        h = await _signup(c)
        answers = {
            url: _answer(
                await c.post("/mcp-connections", headers=h, json={"name": "x", "server_url": url})
            )
            for url in _UNUSABLE
        }
        assert answers == expected
        assert (await c.get("/mcp-connections", headers=h)).json() == []


def _named_by_the_remote(fake: FakeMcpAuthServer, member: str, address: str) -> None:
    fake.resource_metadata_override = fake.resource_override = None
    fake.authorization_server_override = None
    fake.metadata_overrides = {}
    if member == "resource_metadata":
        fake.resource_metadata_override = address
    elif member == "resource":
        fake.resource_override = address
    elif member == "authorization_servers":
        fake.authorization_server_override = address
    else:
        fake.metadata_overrides = {member: address}


async def _connect(c: AsyncClient, h: dict[str, str]) -> httpx.Response:
    return await c.post(
        "/mcp-connections", headers=h, json={"name": "Recorder", "server_url": SERVER_URL}
    )


@pytest.mark.parametrize(
    "member",
    [
        "resource_metadata",
        "resource",
        "authorization_servers",
        "issuer",
        "registration_endpoint",
        "token_endpoint",
        "revocation_endpoint",
    ],
)
async def test_a_servers_metadata_naming_one_is_an_unreachable_server(
    fake: FakeMcpAuthServer, many_pending: None, member: str
) -> None:
    named = [f"https://{AUTH_HOST}{port}/x" for port in _PORTS] + _BAD_BRACKETS + _BAD_NAMES
    async with _client() as c:
        h = await _signup(c)
        answers = {}
        for address in named:
            _named_by_the_remote(fake, member, address)
            answers[address] = _answer(await _connect(c, h))
        assert answers == dict.fromkeys(named, _UNREACHABLE)
        assert (await c.get("/mcp-connections", headers=h)).json() == []
    if member in ("token_endpoint", "revocation_endpoint"):
        # Refused before a client is registered at the remote.
        assert fake.clients == {}


async def test_the_browser_opens_a_name_httpx_does_not(fake: FakeMcpAuthServer) -> None:
    """Only the person's browser opens the authorization endpoint, so what
    httpx can send to says nothing about it."""
    fake.metadata_overrides = {"authorization_endpoint": "https://xn--ls8h.example/authorize"}
    async with _client() as c:
        r = await _connect(c, await _signup(c))
        assert r.status_code == 200, r.text
        assert r.json()["authorize_url"].startswith("https://xn--ls8h.example/authorize?")


def _long(member: str, length: int) -> str:
    base = f"https://{MCP_HOST if member == 'resource' else AUTH_HOST}/"
    return base + "a" * (length - len(base))


_STORED = ["resource", "issuer", "authorization_endpoint", "token_endpoint", "revocation_endpoint"]


@pytest.mark.parametrize(("length", "accepted"), [(2048, True), (2049, False)])
@pytest.mark.parametrize("member", _STORED)
async def test_a_member_longer_than_its_column_is_an_unreachable_server(
    fake: FakeMcpAuthServer, member: str, length: int, accepted: bool
) -> None:
    """On d87ee7608 2,049 characters answered 500: the database refused the row."""
    address = _long(member, length)
    _named_by_the_remote(fake, member, address)
    if member == "issuer":  # the resource must name the same one
        fake.authorization_server_override = address
    async with _client() as c:
        h = await _signup(c)
        r = await _connect(c, h)
        if accepted:
            assert r.status_code == 200, r.text
        else:
            assert _answer(r) == _UNREACHABLE
            assert (await c.get("/mcp-connections", headers=h)).json() == []
            assert fake.clients == {}
