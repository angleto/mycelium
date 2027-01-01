"""A body that is no text, and a string no column can hold, on every route that
takes a JSON body (task e4d25d5d).

Seen failing: the zero character on d87ee7608; the bytes that are not UTF-8 with
the handler of 9d0e5dbe, which repeated them (9c83d3b1 had corrected it, and
nothing asked for it); what the check before the routes cannot parse, on
80610c399.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from fastapi import params
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update

from mycelium_api.invalid_request import refuse_broken_text
from mycelium_api.main import app
from mycelium_core.db import admin_session
from mycelium_core.models.auth_tokens import RefreshToken
from mycelium_core.models.user import User
from mycelium_core.services import auth

_JSON = {"content-type": "application/json"}


def _client() -> AsyncClient:
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    return AsyncClient(transport=transport, base_url="http://t", timeout=60)


def _routes(*, files: bool = False) -> list[tuple[str, str]]:
    found = [
        (method, "/".join(str(uuid.uuid4()) if p[:1] == "{" else p for p in r.path.split("/")))
        for r in app.routes
        if isinstance(r, APIRoute)
        and r.body_field is not None
        and isinstance(r.body_field.field_info, params.Form) is files
        for method in sorted(r.methods)
    ]
    some = {("POST", "/auth/me/avatar")} if files else {("POST", "/auth/login"), ("POST", "/tasks")}
    assert some <= set(found)
    return found


@pytest.fixture
def signed_in() -> Iterator[None]:
    """Whoever asks is let in: a route that refuses the caller first would hide
    what it does with the body."""
    before = dict(app.dependency_overrides)
    for route in app.routes:
        if isinstance(route, APIRoute):
            app.dependency_overrides |= {
                inner.call: lambda: None
                for inner in route.dependant.dependencies
                if inner.call is not None and inner.call is not refuse_broken_text
            }
    yield
    app.dependency_overrides.clear()
    app.dependency_overrides.update(before)


@pytest.mark.parametrize("kind", [None, "text/plain", "application/json"])
async def test_bytes_that_are_no_text_are_refused_by_every_route(
    signed_in: None, kind: str | None
) -> None:
    headers = {} if kind is None else {"content-type": kind}
    async with _client() as c:
        answers = {
            (method, url): (
                await c.request(method, url, content=b"\xff\xfe\xfd", headers=headers)
            ).status_code
            for method, url in _routes()
        }
    assert {k: v for k, v in answers.items() if v not in (400, 422)} == {}


#: Bodies the check before the routes looks at, for a zero byte or an escape in
#: them, and that no parser takes; and two it takes, each with half a pair or a
#: zero in it.
_UNREADABLE = {
    "a zero byte, then a brace": b"\x00{",
    "a zero byte": b"\x00",
    "not utf-16": b"\xff\xfe\x00",
    "three bytes of half a pair alone": b"\xed\xa0",
    "an escape, cut": rb'{"a":"\u0000"',
    "20,000 deep": b"[" * 20_000 + rb'"\u0000"' + b"]" * 20_000,
    "three bytes of half a pair in a string": b'{"email":"\xed\xa0\x80"}',
    "a zero in a string": rb'{"email":"a\u0000@example.test","password":"pw-strong-123"}',
}

#: The framework reads the first two as JSON, and no other.
_KINDS = [
    "application/json",
    "application/x+json",
    "text/x+json",
    "+json",
    "a/b/c+json",
    "text/plain",
    None,
]


async def _refused(routes: list[tuple[str, str]]) -> dict[tuple[str, str, str | None], int]:
    """What is answered with anything but a 4xx."""
    wrong = {}
    async with _client() as c:
        for method, url in routes:
            for name, body in _UNREADABLE.items():
                for kind in _KINDS:
                    headers = {} if kind is None else {"content-type": kind}
                    r = await c.request(method, url, content=body, headers=headers)
                    if not 400 <= r.status_code < 500:
                        wrong[url, name, kind] = r.status_code
    return wrong


async def test_what_the_check_cannot_parse_is_left_to_the_framework() -> None:
    """To a caller nobody knows, by two routes that take JSON and by every one
    that takes a file, which the check also runs on."""
    public = [("POST", "/auth/login"), ("POST", "/auth/refresh")]
    assert await _refused(public + _routes(files=True)) == {}


async def test_a_route_that_takes_a_file_refuses_it_from_whoever_it_knows(signed_in: None) -> None:
    assert await _refused(_routes(files=True)) == {}


async def test_a_zero_character_is_refused_by_every_route() -> None:
    wrong = []
    async with _client() as c:
        for method, url in _routes():
            r = await c.request(method, url, content=rb'{"email": "\u0000"}', headers=_JSON)
            if r.status_code != 422 or r.json()["detail"][0]["type"] != "string_nul":
                wrong.append((method, url, r.status_code))
    assert wrong == []


@pytest.mark.parametrize(
    "body",
    [
        rb'{"email": "a\u0000@example.test", "password": "pw-strong-123"}',
        '{"email": "a\\u0000@example.test"}'.encode("utf-16"),
        '{"email": "a\\u0000@example.test"}'.encode("utf-32-be"),
        rb'{"a\u0000": 1}',
        rb'{"a": [{"b": ["\\\u0000"]}]}',
    ],
    ids=["a value", "utf-16", "utf-32", "a key", "deep, after a backslash"],
)
async def test_a_zero_is_found_wherever_it_is(body: bytes) -> None:
    async with _client() as c:
        r = await c.post("/auth/login", content=body, headers=_JSON)
    assert (r.status_code, r.json()["detail"][0]["type"]) == (422, "string_nul"), r.text


@pytest.mark.parametrize("name", [rb"a\\u0000", rb"a\\\\u0000", rb"\ud83c\udf44", rb"a\u0001"])
async def test_what_only_looks_like_one_is_text(name: bytes) -> None:
    body = b'{"email": "%s@example.test", "password": "pw-strong-123"}' % name
    async with _client() as c:
        r = await c.post("/auth/login", content=body, headers=_JSON)
    assert r.status_code == 401, r.text


async def test_a_body_in_two_bytes_a_character_is_read() -> None:
    body = '{"email": "a@example.test", "password": "pw-strong-123"}'.encode("utf-16")
    async with _client() as c:
        r = await c.post("/auth/login", content=body, headers=_JSON)
    assert r.status_code == 401, r.text


@pytest.mark.parametrize("confirmed", [True, False])
async def test_a_disabled_account_renews_nothing(
    confirmed: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mycelium_core.config import get_settings

    email = f"{uuid.uuid4().hex[:10]}@example.test"
    async with admin_session() as s:
        made = await auth.signup(s, email=email, password="pw-strong-123", org_name="W")
    pair = await auth.login(email=email, password="pw-strong-123")
    body = {"refresh_token": pair.refresh_token}
    mine = select(
        func.count(), func.count(RefreshToken.used_at), func.count(RefreshToken.revoked_at)
    ).where(RefreshToken.user_id == made.user_id)
    if not confirmed:
        monkeypatch.setenv("MYCELIUM_REQUIRE_EMAIL_VERIFICATION", "true")
        get_settings.cache_clear()
    try:
        async with _client() as c:
            unknown = await c.post("/auth/refresh", json={"refresh_token": "x" * 40})
            async with admin_session() as s:
                off = {"is_active": False} | ({} if confirmed else {"email_verified_at": None})
                await s.execute(update(User).where(User.id == made.user_id).values(**off))
                before = (await s.execute(mine)).one()
            refused = await c.post("/auth/refresh", json=body)
            async with admin_session() as s:
                assert (await s.execute(mine)).one() == before
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
    said, other = refused.json(), unknown.json()
    assert said.pop("correlation_id") != other.pop("correlation_id")
    assert (refused.status_code, said) == (unknown.status_code, other) == (401, other)
