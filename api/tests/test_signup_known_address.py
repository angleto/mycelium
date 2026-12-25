"""A signup with an address that already has an account (task f5a8f50a).

Observed on 983e654b: 500 in each case, from the unique constraint on the
address, against 200 for a new one: the person who pressed twice saw a server
error, and the status told anyone which addresses are registered.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterator

import pytest
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select, text

from mycelium_api.main import app
from mycelium_api.route_scopes import PUBLIC, ROUTE_SCOPES
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session
from mycelium_core.models.user import User
from mycelium_core.services import auth
from mycelium_core.services.mailer import OutboundEmail, set_mailer

_FIRST, _SECOND = "the-first-password-1", "another-password-2"


class _FakeMailer:
    """Keeps the mails. ``slow`` holds each one, so that of two signups at once
    the first is still open when the second meets its address."""

    def __init__(self) -> None:
        self.sent: list[OutboundEmail] = []
        self.slow = 0.0

    async def send(self, message: OutboundEmail) -> None:
        await asyncio.sleep(self.slow)
        self.sent.append(message)


@pytest.fixture
def mailer() -> Iterator[_FakeMailer]:
    fake = _FakeMailer()
    set_mailer(fake)
    yield fake  # the root conftest puts the LogMailer back after every test


@pytest.fixture
def confirmed_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "require_email_verification", True)


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def _signup(email: str, password: str = _SECOND) -> Response:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        return await c.post("/auth/signup", json={"email": email, "password": password})


def _said(r: Response) -> tuple[int, bytes, dict[str, str]]:
    """All a caller is told, but for the identifier every answer has of its own."""
    return (
        r.status_code,
        re.sub(rb'"correlation_id":"[0-9a-f]+"', b"", r.content),
        {k: v for k, v in r.headers.items() if k != "x-correlation-id"},
    )


async def _accounts(email: str) -> tuple[int, int]:
    """Users with the address, and the workspaces they are in."""
    async with admin_session() as s:
        users = (
            (await s.execute(select(User).where(func.lower(User.email) == email.lower())))
            .scalars()
            .all()
        )
        workspaces = 0
        for user in users:
            rows = await s.execute(
                text("SELECT org_id FROM list_user_organizations(:u)"), {"u": str(user.id)}
            )
            workspaces += len(rows.all())
    return len(users), workspaces


async def _password_is(email: str, password: str) -> bool:
    async with admin_session() as s:
        user = (await s.execute(select(User).where(User.email == email))).scalar_one()
    return auth.verify_password(password, user.password_hash)


async def _confirm(mail: OutboundEmail) -> None:
    found = re.search(r"/verify-email#token=(\S+)", mail.body)
    assert found, mail.body
    async with admin_session() as s:
        await auth.verify_email(s, raw_token=found[1])


@pytest.mark.usefixtures("confirmed_first")
async def test_an_address_still_to_confirm_gets_a_new_link(mailer: _FakeMailer) -> None:
    email = _email()
    new = await _signup(email, _FIRST)
    again = await _signup(email.upper())
    assert new.status_code == 200, new.text
    assert _said(again) == _said(new)
    assert [m.to for m in mailer.sent] == [email, email]
    assert "/forgot-password" in mailer.sent[1].body
    await _confirm(mailer.sent[1])
    assert await _accounts(email) == (1, 1)
    assert await _password_is(email, _FIRST) and not await _password_is(email, _SECOND)


@pytest.mark.usefixtures("confirmed_first")
async def test_a_confirmed_address_is_told_it_has_an_account(mailer: _FakeMailer) -> None:
    email = _email()
    new = await _signup(email, _FIRST)
    await _confirm(mailer.sent[0])
    again = await _signup(email)
    assert _said(again) == _said(new)
    assert [m.to for m in mailer.sent] == [email, email]
    told = mailer.sent[1].body
    assert "/login" in told and "/forgot-password" in told and "token=" not in told
    assert await _accounts(email) == (1, 1)
    assert await _password_is(email, _FIRST)


async def test_where_nothing_is_confirmed_it_is_refused(mailer: _FakeMailer) -> None:
    email = _email()
    assert (await _signup(email, _FIRST)).status_code == 200
    again = await _signup(email)
    assert again.status_code == 409, again.text
    assert again.json()["code"] == "auth.address_taken"
    assert mailer.sent == []
    assert await _accounts(email) == (1, 1)
    assert await _password_is(email, _FIRST)


@pytest.mark.usefixtures("confirmed_first")
async def test_two_at_once_make_one_account(mailer: _FakeMailer) -> None:
    email = _email()
    mailer.slow = 0.5
    one, other = await asyncio.gather(_signup(email), _signup(email))
    assert one.status_code == 200, one.text
    assert _said(one) == _said(other)
    assert [m.to for m in mailer.sent] == [email, email]
    assert await _accounts(email) == (1, 1)


async def test_two_at_once_where_nothing_is_confirmed() -> None:
    email = _email()
    answers = await asyncio.gather(_signup(email), _signup(email))
    assert sorted(r.status_code for r in answers) == [200, 409]
    assert await _accounts(email) == (1, 1)


@pytest.mark.usefixtures("confirmed_first")
async def test_the_mails_to_a_known_address_are_capped(mailer: _FakeMailer) -> None:
    email = _email()
    cap = get_settings().auth_throttle_mail_per_recipient
    answers = [await _signup(email) for _ in range(cap + 1)]
    assert [r.status_code for r in answers] == [200] * cap + [429]
    assert len(mailer.sent) == cap


@pytest.mark.usefixtures("confirmed_first")
async def test_the_mails_speak_the_holders_language(mailer: _FakeMailer) -> None:
    email = _email()
    await _signup(email)
    async with admin_session() as s:
        user = (await s.execute(select(User).where(User.email == email))).scalar_one()
        user.language = "it"
    await _signup(email)
    await _confirm(mailer.sent[1])
    await _signup(email)
    assert [m.subject for m in mailer.sent] == [
        "Verify your email",
        "Conferma il tuo indirizzo email",
        "Hai già un account",
    ]


# ---- what an outsider learns with a signup and the requests after it -------


def _open_routes_naming_an_address() -> dict[str, set[str]]:
    """Each route under /auth that answers without a session and takes an
    address, with the fields of its body: from the app, so a new one is tried too."""
    return {
        route.path: set(route.body_field.field_info.annotation.model_fields)  # type: ignore[union-attr]
        for route in app.routes
        if isinstance(route, APIRoute)
        and route.path.startswith("/auth/")
        and any(ROUTE_SCOPES[(method, route.path)] is PUBLIC for method in route.methods)
        and route.body_field is not None
        and "email" in route.body_field.field_info.annotation.model_fields  # type: ignore[union-attr]
    }


@pytest.mark.usefixtures("confirmed_first")
async def test_no_answer_tells_the_three_kinds_of_address_apart(mailer: _FakeMailer) -> None:
    """A stranger signs up with an address that has no account, one to confirm or
    a confirmed one, then sends the same two values to every other open route. On
    fceaa2c8 both logins answered 403 ``auth.email_not_verified`` for the first
    kind and 401 for the others."""
    kinds = {kind: _email() for kind in ("new", "to confirm", "confirmed")}
    for kind in ("to confirm", "confirmed"):
        await _signup(kinds[kind], _FIRST)
    await _confirm(mailer.sent[-1])
    for email in kinds.values():
        assert (await _signup(email)).status_code == 200
    routes = _open_routes_naming_an_address()
    assert {"/auth/signup", "/auth/login", "/auth/login-mfa"} < set(routes)
    typed = {"password": _SECOND, "totp_code": "000000"}
    for path, fields in routes.items():
        said = {}
        for kind, email in kinds.items():
            body = {"email": email, **{k: v for k, v in typed.items() if k in fields}}
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                said[kind] = _said(await c.post(path, json=body))
        assert said["new"] == said["to confirm"] == said["confirmed"], path
        if path.startswith("/auth/login"):
            assert said["new"][0] == 401, path
