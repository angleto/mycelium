"""A request whose URL cannot be read is the caller's error, never a fault of ours
(task 00d030c3).

``request.url`` raises ``ValueError`` for a square bracket left open or around
what is no IP literal, in the ``Host`` header or in a request target with no
leading slash, and HTTP servers pass both on. Observed on 5159dbb21, over uvicorn
with either parser: the discovery document and ``/mcp`` answered a caller with no
login 500, ``POST /mcp-connections`` one with a login, and the handler of an
unhandled error raised in its turn, so the answer held no envelope.
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response

from mycelium_api import correlation
from mycelium_api.app import create_app
from mycelium_core.config import get_settings
from mycelium_core.i18n import MessageCode
from mycelium_mcp import server_http
from mycelium_mcp.server_http import REGISTRY_PATH, make_mcp_app

_UNREADABLE = ["[::g]", "[::1", "::1]", "[]", "[::1]x"]
# Served as before. Those this server would not describe itself under are
# ``public_origin``'s business, not a reason to refuse the request.
_READABLE = {
    "localhost": "http://localhost",
    "127.0.0.1:8000": "http://127.0.0.1:8000",
    "[::1]:8000": "http://[::1]:8000",
    "EXAMPLE.COM": "http://EXAMPLE.COM",
    "example.com.": "http://localhost",
    "my_service:8000": "http://localhost",
    "user@evil.example": "http://localhost",
    "a.example:abc": "http://localhost",
    "": "http://localhost",
}
_DISCOVERY = "/.well-known/oauth-authorization-server"

_APP = create_app()


async def _boom(rest: str = "") -> None:
    raise RuntimeError("boom")


_APP.add_api_route("/_t/boom", _boom)
_APP.add_api_route("/_t/boom/{rest:path}", _boom)


def _client(app: object = _APP) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),  # type: ignore[arg-type]
        base_url="http://t",
    )


async def _answer(app: Any, method: str, target: str, host: bytes) -> int:
    """The status for a request target ``httpx`` will not send, as uvicorn hands
    it to the application (measured with both parsers for ``*]``)."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": target,
        "raw_path": target.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", host)],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 8000),
    }
    statuses: list[int] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    await app(scope, receive, send)
    [status] = statuses
    return status


def _refused(r: Response) -> None:
    assert r.status_code == 400, r.text
    body = r.json()
    assert body["code"] == MessageCode.REQUEST_URL_UNREADABLE.value
    assert body["detail"]
    assert r.headers[correlation.HEADER] == body["correlation_id"]


@pytest.fixture
def public_base_url() -> Iterator[str]:
    """The setting production runs with, which names the server whatever the
    request says."""
    saved = os.environ.get("MYCELIUM_PUBLIC_BASE_URL")
    os.environ["MYCELIUM_PUBLIC_BASE_URL"] = "https://m.example"
    get_settings.cache_clear()
    try:
        yield "https://m.example"
    finally:
        if saved is None:
            os.environ.pop("MYCELIUM_PUBLIC_BASE_URL", None)
        else:
            os.environ["MYCELIUM_PUBLIC_BASE_URL"] = saved
        get_settings.cache_clear()


@pytest.mark.parametrize("host", _UNREADABLE)
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", _DISCOVERY),
        ("GET", "/.well-known/oauth-protected-resource/mcp"),
        ("GET", "/oauth/authorize"),
        ("POST", "/oauth/token"),
        ("POST", "/mcp"),
        ("POST", f"/mcp{REGISTRY_PATH}"),
        ("GET", "/_t/boom"),
        # Routes that read no URL: every route refuses it, the probe's too,
        # and the redirect to the path without its slash is not sent.
        ("GET", "/healthz"),
        ("GET", "/healthz/"),
    ],
)
async def test_it_is_refused_with_no_login(method: str, path: str, host: str) -> None:
    async with _client() as c:
        _refused(await c.request(method, path, headers={"Host": host}))


async def test_the_refusal_keeps_the_callers_identifier() -> None:
    sent = {"Host": "[::g]", correlation.HEADER: "abcdef0123456789"}
    async with _client() as c:
        r = await c.get(_DISCOVERY, headers=sent)
    _refused(r)
    assert r.headers[correlation.HEADER] == "abcdef0123456789"


async def test_a_forwarded_host_does_not_excuse_it() -> None:
    sent = {"Host": "[::g]", "X-Forwarded-Host": "m.example"}
    async with _client() as c:
        _refused(await c.get(_DISCOVERY, headers=sent))


async def test_a_forwarded_host_no_url_can_hold_is_only_ignored() -> None:
    sent = {"Host": "a.example", "X-Forwarded-Host": "[::g]"}
    async with _client() as c:
        r = await c.get(_DISCOVERY, headers=sent)
    assert (r.status_code, r.json()["issuer"]) == (200, "http://a.example")


async def test_a_public_base_url_does_not_excuse_it(public_base_url: str) -> None:
    async with _client() as c:
        _refused(await c.get(_DISCOVERY, headers={"Host": "[::g]"}))
        _refused(await c.post("/mcp", headers={"Host": "[::g]"}))
        r = await c.get(_DISCOVERY, headers={"Host": "a.example"})
    assert (r.status_code, r.json()["issuer"]) == (200, public_base_url)


async def test_of_two_host_lines_the_first_is_the_one_read() -> None:
    """What reads the URL reads the first line, so the refusal does too."""
    async with _client() as c:
        _refused(await c.get(_DISCOVERY, headers=[("Host", "[::g]"), ("Host", "a.example")]))
        r = await c.get(_DISCOVERY, headers=[("Host", "a.example"), ("Host", "[::g]")])
    assert (r.status_code, r.json()["issuer"]) == (200, "http://a.example")


@pytest.mark.parametrize("target", ["*]", "*["])
async def test_a_target_no_url_can_hold_is_refused_under_a_good_host(target: str) -> None:
    assert await _answer(_APP, "GET", target, b"a.example") == 400
    assert await _answer(make_mcp_app(), "GET", target, b"a.example") == 400
    # The asterisk alone is a target a URL holds: not found, not refused.
    assert await _answer(_APP, "OPTIONS", "*", b"a.example") == 404


async def test_connecting_an_mcp_server_refuses_it_and_stores_nothing() -> None:
    async with _client() as c:
        a = (
            await c.post(
                "/auth/signup",
                json={"email": f"{uuid.uuid4().hex[:10]}@example.test", "password": "pw-strong-1"},
            )
        ).json()
        h = {"Authorization": f"Bearer {a['token']}", "X-Workspace-Id": a["workspace_id"]}
        new = {"name": "x", "server_url": "https://1.1.1.1/mcp"}
        for host in _UNREADABLE:
            _refused(await c.post("/mcp-connections", headers={**h, "Host": host}, json=new))
        assert (await c.get("/mcp-connections", headers=h)).json() == []


@pytest.mark.parametrize("path", ["/", REGISTRY_PATH])
@pytest.mark.parametrize("host", _UNREADABLE)
async def test_the_mcp_app_alone_refuses_it_before_the_token(
    host: str, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def looked_at(raw: str) -> None:
        raise AssertionError("the token was looked at")

    monkeypatch.setattr(server_http.agent_tokens_svc, "authenticate", looked_at)
    async with _client(make_mcp_app()) as c:
        for sent in ({"Host": host}, {"Host": host, "Authorization": "Bearer mycelium_at_x"}):
            r = await c.post(path, headers=sent)
            assert r.status_code == 400, r.text
            assert r.json()["error"]


@pytest.mark.parametrize(
    ("host", "issuer"), _READABLE.items(), ids=[h or "empty" for h in _READABLE]
)
async def test_a_host_a_url_can_hold_is_served(host: str, issuer: str) -> None:
    async with _client() as c:
        r = await c.get(_DISCOVERY, headers={"Host": host})
        assert (r.status_code, r.json()["issuer"]) == (200, issuer)
        r = await c.post("/mcp", headers={"Host": host})
        assert r.status_code == 401
        assert f'"{issuer}/.well-known/' in r.headers["www-authenticate"]


@pytest.mark.parametrize(
    ("scope_path", "logged"),
    [
        ({"path": "/x\nforged line"}, "path=/x%0Aforged%20line"),
        ({"path": "/x\r\x1b[31m"}, "path=/x%0D%1B%5B31m"),
        ({"path": "/x\udc80"}, "path=/x%5Cudc80"),
        ({}, "path="),
    ],
    ids=["newline", "carriage-return-escape", "half-a-pair", "no-path"],
)
async def test_the_handler_of_a_fault_reads_no_url_and_logs_one_line(
    scope_path: dict[str, str], logged: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Driven past the refusal: whatever reaches the handler, it answers."""
    from starlette.requests import Request

    from mycelium_api.app import _unhandled

    scope = {
        "type": "http",
        "method": "GET",
        "headers": [(b"host", b"[::g]")],
        "query_string": b"\xff",
        **scope_path,
    }
    with caplog.at_level(logging.ERROR, logger="mycelium_api.app"):
        r = await _unhandled(Request(scope), RuntimeError("boom"))
    assert r.status_code == 500
    [record] = caplog.records
    assert record.getMessage().endswith(logged)
    assert "\n" not in record.getMessage()
    assert "\r" not in record.getMessage()
