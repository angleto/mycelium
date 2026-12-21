"""The open /auth routes are bounded per network origin, and the mails they
send per recipient, without telling whether the address exists
(task 00e6eb46).

Observed on 2026-12-18 against the version before the throttle (router and
auth service as on 2.6 at a0994649): 7 of these 8 tests failed. Past the
budget signup and login answered 200 and forgot-password 204 where 429 is
expected, forgot-password sent six mails to one address where five are
expected, resend-verification eight where six are, and the table stayed
empty. ``test_the_service_path_is_not_charged`` passed there as it does
here: it guards against charging too much, not against the defect.

The budgets are the production defaults. The origin is set through
X-Forwarded-For with the in-process peer declared a trusted proxy, which is
how production attributes a request (``deps._resolve_issuer_client_ip``).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from tests_helpers import peak_connections

from mycelium_api.main import app
from mycelium_api.route_scopes import PUBLIC, ROUTE_SCOPES
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session
from mycelium_core.services.auth import signup
from mycelium_core.services.mailer import OutboundEmail, set_mailer

_PASSWORD = "pw-strong-123"


class _FakeMailer:
    def __init__(self) -> None:
        self.sent: list[OutboundEmail] = []

    async def send(self, message: OutboundEmail) -> None:
        self.sent.append(message)


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


def _from(address: str) -> dict[str, str]:
    return {"X-Forwarded-For": address}


@pytest.fixture
def mailer() -> Iterator[_FakeMailer]:
    fake = _FakeMailer()
    set_mailer(fake)
    yield fake  # the root conftest puts the LogMailer back after every test


@pytest.fixture(autouse=True)
def _peer_is_a_trusted_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "issuer_key_trusted_proxies", ["127.0.0.0/8"])


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def test_signup_past_the_origin_budget_is_refused() -> None:
    budget = get_settings().auth_throttle_account_per_origin
    async with _client() as c:
        for _ in range(budget):
            r = await c.post(
                "/auth/signup",
                json={"email": _email(), "password": _PASSWORD},
                headers=_from("203.0.113.5"),
            )
            assert r.status_code == 200, r.text
        refused = await c.post(
            "/auth/signup",
            json={"email": _email(), "password": _PASSWORD},
            headers=_from("203.0.113.5"),
        )
        other = await c.post(
            "/auth/signup",
            json={"email": _email(), "password": _PASSWORD},
            headers=_from("198.51.100.7"),
        )
    assert refused.status_code == 429, refused.text
    assert refused.json()["code"] == "auth.rate_limited"
    assert other.status_code == 200, other.text


async def test_failed_logins_spend_the_origin_budget() -> None:
    """A wrong password is the request the bound exists for, so it counts
    although the route fails; and once spent, the right password is refused
    too, before it is checked. Each wrong attempt names a fresh address so
    the per-account lockout never fires and only the origin bound is seen."""
    email = _email()
    async with admin_session() as s:
        await signup(s, email=email, password=_PASSWORD, org_name="Personal")
    budget = get_settings().auth_throttle_password_per_origin
    async with _client() as c:
        for _ in range(budget):
            r = await c.post(
                "/auth/login",
                json={"email": _email(), "password": "wrong-password-1"},
                headers=_from("203.0.113.9"),
            )
            assert r.status_code == 401, r.text
        refused = await c.post(
            "/auth/login",
            json={"email": email, "password": _PASSWORD},
            headers=_from("203.0.113.9"),
        )
        elsewhere = await c.post(
            "/auth/login",
            json={"email": email, "password": _PASSWORD},
            headers=_from("198.51.100.9"),
        )
    assert refused.status_code == 429, refused.text
    assert refused.json()["code"] == "auth.rate_limited"
    assert elsewhere.status_code == 200, elsewhere.text


async def test_an_ended_window_admits_again() -> None:
    budget = get_settings().auth_throttle_mail_per_origin
    async with _client() as c:
        for _ in range(budget):
            r = await c.post(
                "/auth/forgot-password", json={"email": _email()}, headers=_from("203.0.113.20")
            )
            assert r.status_code == 204, r.text
        refused = await c.post(
            "/auth/forgot-password", json={"email": _email()}, headers=_from("203.0.113.20")
        )
        assert refused.status_code == 429, refused.text
        async with admin_session() as s:
            await s.execute(
                text(
                    "UPDATE auth_throttle SET window_start = now() - make_interval(secs => :w)"
                    " - interval '1 second'"
                ),
                {"w": get_settings().auth_throttle_window_seconds},
            )
        admitted = await c.post(
            "/auth/forgot-password", json={"email": _email()}, headers=_from("203.0.113.20")
        )
    assert admitted.status_code == 204, admitted.text
    async with admin_session() as s:
        rows = (await s.execute(text("SELECT count(*) FROM auth_throttle"))).scalar_one()
    # The ended rows were swept by the charge that admitted the request; only
    # the two rows it charged remain, its origin's and its address's.
    assert rows == 2


@pytest.mark.parametrize("route", ["/auth/forgot-password", "/auth/resend-verification"])
async def test_mails_to_one_address_are_refused_past_the_cap_known_or_not(
    route: str, mailer: _FakeMailer
) -> None:
    """Every request comes from a different origin, so only the recipient cap
    can refuse. Observed on 8fa24afb: the sixth answered as if a mail had
    left, and an unknown address was never counted."""
    known = _email()
    async with admin_session() as s:
        await signup(s, email=known, password=_PASSWORD, org_name="Personal")
    mailer.sent.clear()
    cap = get_settings().auth_throttle_mail_per_recipient
    seen: dict[str, list[tuple[int, str | None]]] = {}
    async with _client() as c:
        for who in (known, _email()):
            seen[who] = []
            for i in range(cap + 1):
                r = await c.post(
                    route,
                    json={"email": who.upper() if i % 2 else who},
                    headers=_from(f"203.0.{len(seen)}.{i + 1}"),
                )
                seen[who].append((r.status_code, r.json()["code"] if r.content else None))
        elsewhere = await c.post(route, json={"email": _email()}, headers=_from("198.51.100.200"))
    known_answers, unknown_answers = seen.values()
    assert known_answers == unknown_answers
    assert known_answers[-1] == (429, "auth.rate_limited")
    assert all(status in (202, 204) for status, _ in known_answers[:-1])
    assert elsewhere.is_success
    assert [m.to for m in mailer.sent] == [known] * cap


async def test_the_signups_mail_spends_the_recipients_cap(
    mailer: _FakeMailer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Observed on 8fa24afb: six mails to one address, the signup's uncounted."""
    monkeypatch.setattr(get_settings(), "require_email_verification", True)
    email = _email()
    cap = get_settings().auth_throttle_mail_per_recipient
    async with _client() as c:
        with peak_connections() as peak:
            first = await c.post(
                "/auth/signup",
                json={"email": email, "password": _PASSWORD},
                headers=_from("198.51.100.49"),
            )
        assert first.status_code == 200, first.text
        assert peak() == 1
        answers = [
            (
                await c.post(
                    "/auth/resend-verification",
                    json={"email": email},
                    headers=_from(f"198.51.100.{50 + i}"),
                )
            ).status_code
            for i in range(cap)
        ]
        # An address whose cap is spent takes no signup mail either.
        spent = _email()
        for i in range(cap):
            await c.post(
                "/auth/forgot-password", json={"email": spent}, headers=_from(f"192.0.2.{i + 1}")
            )
        refused = await c.post(
            "/auth/signup",
            json={"email": spent, "password": _PASSWORD},
            headers=_from("192.0.2.99"),
        )
    assert answers == [202] * (cap - 1) + [429]
    assert [m.to for m in mailer.sent] == [email] * cap
    assert refused.status_code == 429, refused.text
    async with admin_session() as s:
        made = await s.execute(text("SELECT count(*) FROM users WHERE email = :e"), {"e": spent})
        assert made.scalar_one() == 0


async def test_a_signup_that_sends_no_mail_spends_no_mail_cap() -> None:
    email = _email()
    async with _client() as c:
        r = await c.post("/auth/signup", json={"email": email, "password": _PASSWORD})
    assert r.status_code == 200, r.text
    async with admin_session() as s:
        rows = (await s.execute(text("SELECT count(*) FROM auth_throttle"))).scalar_one()
    assert rows == 1  # the origin's


# The device grant's two open routes have a bound of their own
# (``services.device_authorization``).
_OPEN_AUTH_ROUTES = sorted(
    path
    for (method, path), scope in ROUTE_SCOPES.items()
    if scope is PUBLIC
    and method == "POST"
    and path.startswith("/auth/")
    and not path.startswith("/auth/device/")
)


@pytest.mark.parametrize("route", _OPEN_AUTH_ROUTES)
async def test_every_open_auth_route_is_charged_to_its_origin(
    route: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enumerated from the route table, so a new open route without a charge
    fails here. An empty body is charged like any other request."""
    for budget in ("account", "mail", "password", "token"):
        monkeypatch.setattr(get_settings(), f"auth_throttle_{budget}_per_origin", 1)
    async with _client() as c:
        first = await c.post(route, json={}, headers=_from("203.0.113.77"))
        second = await c.post(route, json={}, headers=_from("203.0.113.77"))
    assert first.status_code == 422, first.text
    assert second.status_code == 429, second.text
    assert second.json()["code"] == "auth.rate_limited"


async def test_unattributed_requests_share_one_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no trusted proxy configured a forwarded request cannot be
    attributed; two different forwarded addresses then spend one budget
    rather than escaping the bound."""
    monkeypatch.setattr(get_settings(), "issuer_key_trusted_proxies", [])
    budget = get_settings().auth_throttle_account_per_origin
    async with _client() as c:
        for i in range(budget):
            r = await c.post(
                "/auth/signup",
                json={"email": _email(), "password": _PASSWORD},
                headers=_from(f"203.0.113.{i + 1}"),
            )
            assert r.status_code == 200, r.text
        refused = await c.post(
            "/auth/signup",
            json={"email": _email(), "password": _PASSWORD},
            headers=_from("198.51.100.77"),
        )
    assert refused.status_code == 429, refused.text


async def test_the_service_path_is_not_charged() -> None:
    """The admin bootstrap calls the signup service, not the route."""
    budget = get_settings().auth_throttle_account_per_origin
    async with admin_session() as s:
        for _ in range(budget + 1):
            await signup(s, email=_email(), password=_PASSWORD, org_name="Personal")
    async with admin_session() as s:
        rows = (await s.execute(text("SELECT count(*) FROM auth_throttle"))).scalar_one()
    assert rows == 0


async def test_the_table_stores_no_address_in_clear() -> None:
    async with _client() as c:
        await c.post(
            "/auth/forgot-password", json={"email": _email()}, headers=_from("203.0.113.44")
        )
    async with admin_session() as s:
        buckets = (await s.execute(text("SELECT bucket FROM auth_throttle"))).scalars().all()
    assert buckets
    assert all(len(b) == 64 and "203.0.113.44" not in b for b in buckets)


@pytest.mark.parametrize("route", ["/auth/forgot-password", "/auth/resend-verification"])
async def test_a_mail_request_holds_one_connection_at_a_time(
    route: str, mailer: _FakeMailer
) -> None:
    """Observed on ca12bf6c: 2 for both routes, the recipient's charge taking
    a second connection while the request held its own."""
    email = _email()
    async with admin_session() as s:
        await signup(s, email=email, password=_PASSWORD, org_name="W")
    mailer.sent.clear()
    async with _client() as c:
        with peak_connections() as peak:
            r = await c.post(route, json={"email": email}, headers=_from("203.0.113.9"))
    assert r.is_success, r.text
    assert [m.to for m in mailer.sent] == [email]
    assert peak() == 1
