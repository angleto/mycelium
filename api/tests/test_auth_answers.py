"""What the /auth routes answer when something is wrong with the request, and
what the answer lets a caller deduce (task b77eb11c; signup, task f5a8f50a).

Observed on 983e654b, each test: the refresh token used twice took 2
connections; the strings that are no text and the numbers JSON cannot write
were answered 500; a disabled account was answered with no password check; the
two mail routes, and signup, looked the address up and sent the mail before they
answered.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select
from tests_helpers import peak_connections

from mycelium_api.main import app
from mycelium_core import db
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, get_engine
from mycelium_core.models.auth_tokens import RefreshToken
from mycelium_core.models.user import User
from mycelium_core.services import auth
from mycelium_core.services.mailer import OutboundEmail, set_mailer

_PASSWORD = "pw-strong-123"


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _person() -> tuple[str, uuid.UUID]:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    async with admin_session() as s:
        made = await auth.signup(s, email=email, password=_PASSWORD, org_name="W")
    return email, made.user_id


# ---- a refresh token used twice ------------------------------------------


async def test_refreshes_with_a_used_token_do_not_wait_for_each_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Four callers and a pool of two. Each held its connection while it asked
    for a second, so two were enough to stop every other request: with the pool
    as shipped, 38 of 45 were answered 500 on 8fa24afb."""
    email, _ = await _person()
    pair = await auth.login(email=email, password=_PASSWORD)
    body = {"refresh_token": pair.refresh_token}
    async with _client() as c:
        assert (await c.post("/auth/refresh", json=body)).status_code == 200
        await get_engine().dispose()
        with monkeypatch.context() as small:
            small.setenv("MYCELIUM_DB_POOL_SIZE", "2")
            small.setenv("MYCELIUM_DB_MAX_OVERFLOW", "0")
            get_settings.cache_clear()
            small.setattr(db, "_engine", None)
            small.setattr(db, "_sessionmaker", None)
            try:
                answers = await asyncio.gather(
                    *(c.post("/auth/refresh", json=body) for _ in range(4))
                )
            finally:
                await get_engine().dispose()
        get_settings.cache_clear()
    assert [r.status_code for r in answers] == [401] * 4


async def test_a_refresh_token_used_twice_takes_one_connection_and_ends_the_family() -> None:
    email, user_id = await _person()
    pair = await auth.login(email=email, password=_PASSWORD)
    async with _client() as c:
        first = await c.post("/auth/refresh", json={"refresh_token": pair.refresh_token})
        assert first.status_code == 200, first.text
        with peak_connections() as peak:
            again = await c.post("/auth/refresh", json={"refresh_token": pair.refresh_token})
        assert again.status_code == 401, again.text
        assert peak() == 1
        successor = first.json()["refresh_token"]
        assert (await c.post("/auth/refresh", json={"refresh_token": successor})).status_code == 401
    async with admin_session() as s:
        used = select(RefreshToken).where(
            RefreshToken.user_id == user_id, RefreshToken.used_at.is_not(None)
        )
        assert all(r.revoked_at is not None for r in (await s.execute(used)).scalars())


# ---- a body that cannot be repeated ---------------------------------------


def _json_routes() -> list[tuple[str, str]]:
    return [
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute) and route.body_field is not None
        for method in sorted(route.methods)
    ]


_JSON = {"content-type": "application/json"}


async def test_half_a_surrogate_pair_is_refused_by_every_route() -> None:
    routes = _json_routes()
    assert ("POST", "/auth/login") in routes and len(routes) > 100
    wrong = []
    async with _client() as c:
        for method, path in routes:
            url = "/".join(str(uuid.uuid4()) if p.startswith("{") else p for p in path.split("/"))
            r = await c.request(method, url, content=rb'{"email": "\ud800"}', headers=_JSON)
            if r.status_code != 422 or r.json()["detail"][0]["type"] != "string_unicode":
                wrong.append((method, path, r.status_code))
    assert wrong == []


@pytest.mark.parametrize(
    "broken",
    [
        rb'{"email": "\ud800@example.test", "password": "pw-strong-123"}',
        b'{"email": "\xed\xa0\x80@example.test", "password": "pw-strong-123"}',
        '{"email": "\ud800@example.test"}'.encode("utf-16-le", "surrogatepass"),
        '{"email": "\\ud800@example.test"}'.encode("utf-32-be"),
        rb'{"\udfff": 1}',
        rb'{"email": "\ud83c\udf44\ud83c"}',
    ],
    ids=["escaped", "raw", "utf-16", "utf-32", "a key", "after a whole pair"],
)
async def test_half_a_pair_is_found_however_it_is_written(broken: bytes) -> None:
    async with _client() as c:
        r = await c.post("/auth/login", content=broken, headers=_JSON)
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["type"] == "string_unicode"


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/oauth/register", rb'{"redirect_uris": ["https://a.example/"], "client_name": "\ud800"}'),
        ("/oauth/token", rb'{"grant_type": "authorization_code", "code": "\ud800"}'),
    ],
)
async def test_a_route_that_parses_its_own_body_refuses_it_too(path: str, body: bytes) -> None:
    async with _client() as c:
        r = await c.post(path, content=body, headers=_JSON)
    assert r.status_code == 400, r.text


async def test_no_body_is_a_missing_one() -> None:
    async with _client() as c:
        r = await c.post("/auth/login", content=b"", headers=_JSON)
    assert (r.status_code, r.json()["detail"][0]["type"]) == (422, "missing"), r.text


async def test_a_whole_pair_is_text() -> None:
    async with _client() as c:
        r = await c.post(
            "/auth/login",
            content=rb'{"email": "\ud83c\udf44@example.test", "password": "pw-strong-123"}',
            headers=_JSON,
        )
    assert r.status_code == 401, r.text


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-1e999"])
async def test_a_number_json_cannot_write_is_repeated_as_text(number: str) -> None:
    async with _client() as c:
        r = await c.post(
            "/auth/login",
            content=f'{{"email": {number}, "password": "pw-strong-123"}}'.encode(),
            headers=_JSON,
        )
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["loc"] == ["body", "email"]


# ---- what the time tells --------------------------------------------------


@pytest.fixture
def order() -> Iterator[list[str]]:
    """What a request does, in order: its statements, its password checks and
    its mails, and ``answered`` where the answer has left whole."""
    seen: list[str] = []

    class Mailer:
        async def send(self, message: OutboundEmail) -> None:
            seen.append("mail")

    def statement(_c: Any, _cur: Any, sql: str, *_: Any) -> None:
        seen.append(sql)

    set_mailer(Mailer())
    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", statement)
    yield seen
    event.remove(engine, "before_cursor_execute", statement)


async def _post(path: str, body: dict[str, str], order: list[str]) -> int:
    """The request at the level of ASGI: a client sees the answer only once the
    work after it has ended too."""
    status = 0
    sent = json.dumps(body).encode()

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": sent, "more_body": False}

    async def send(message: Any) -> None:
        nonlocal status
        status = message.get("status", status)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            order.append("answered")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "scheme": "http",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json"), (b"host", b"t")],
        "client": ("127.0.0.1", 1),
        "server": ("t", 80),
    }
    await app(scope, receive, send)
    return status


@pytest.mark.parametrize(
    ("path", "mails"),
    [
        ("/auth/signup", (1, 1)),
        ("/auth/forgot-password", (1, 0)),
        ("/auth/resend-verification", (1, 0)),
    ],
)
async def test_a_mail_route_answers_before_it_looks_the_address_up(
    path: str, mails: tuple[int, int], order: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """So the time it takes is the same for every address, the mail server's
    included (31.7 ms against 13.3 with no mail server, on 8fa24afb)."""
    known, _ = await _person()
    monkeypatch.setattr(get_settings(), "require_email_verification", True)
    before = []
    for email, sent in zip((known, f"{uuid.uuid4().hex[:10]}@example.test"), mails, strict=True):
        order.clear()
        body = {"email": email} | ({"password": _PASSWORD} if path == "/auth/signup" else {})
        assert await _post(path, body, order) in (200, 202, 204)
        before.append(order[: order.index("answered")])
        assert order[len(before[-1]) :].count("mail") == sent
    assert before[0] == before[1]
    assert not any("users" in done for done in before[0])


async def test_a_disabled_account_costs_the_check_every_other_costs(
    order: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """22 ms against about 220 on 8fa24afb: the account was refused before the
    password was read."""
    check = auth.verify_password

    def counted(password: str, stored: str) -> bool:
        order.append("checked")
        return check(password, stored)

    monkeypatch.setattr(auth, "verify_password", counted)
    disabled, user_id = await _person()
    active, _ = await _person()
    async with admin_session() as s:
        (await s.execute(select(User).where(User.id == user_id))).scalar_one().is_active = False

    done = {}
    for name, email, password in (
        ("disabled", disabled, _PASSWORD),
        ("wrong password", active, "wrong-password-1"),
        ("absent", f"{uuid.uuid4().hex[:10]}@example.test", _PASSWORD),
    ):
        order.clear()
        assert await _post("/auth/login", {"email": email, "password": password}, order) == 401
        done[name] = list(order)
    assert done["disabled"] == done["wrong password"]
    assert [d.count("checked") for d in done.values()] == [1, 1, 1]


async def test_mail_that_fails_after_the_answer_is_logged_without_the_address(
    order: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    class Broken:
        async def send(self, message: OutboundEmail) -> None:
            raise RuntimeError(f"no route to {message.to}")

    known, _ = await _person()
    set_mailer(Broken())
    assert await _post("/auth/forgot-password", {"email": known}, order) == 204
    assert "RuntimeError" in caplog.text
    assert known not in caplog.text
