"""Failed logins slow the unrecognised client and never lock the account
(task 199d282a, docs/adr/0125).

What is asserted, each against the production schedule (5 free attempts, then
waits from 30 s, a limit of 100):
- an unknown address and a known one answer the same sequence;
- an attacker filling an address's count does not slow the owner's device,
  and a device token of another account buys nothing;
- a wait that has passed admits again, and a session clears the count;
- at the limit an unrecognised client is refused until a known device signs
  in or the password is reset;
- a wrong second factor counts like a wrong password;
- a burst of parallel attempts cannot all slip past the free ones;
- a session already open keeps refreshing while its address is slowed.

Observed on 2026-12-18 against the version before (the auth-throttle line at
2ac13e4f, account lockout, schema at 0104), with the schedule's figures
written as literals since that version has no such settings: the record is
beside each test whose failure there shows the defect. Two failed there for a
reason other than the one they test: the owner's-device test stopped at
reading ``device_token``, which that version does not return, and the burst
test ran out of database connections before it could count. The second was a
defect of its own, a login waiting for a second connection while it held
one; the first version of the delay kept it, and the burst failed on it again
at b03e38c7. ``test_a_login_holds_one_connection_at_a_time`` holds it.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pyotp
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text
from tests_helpers import peak_connections

from mycelium_api.main import app
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session
from mycelium_core.services import auth as A
from mycelium_core.services import auth_throttle
from mycelium_core.services import mfa as M

_PW = "pw-strong-123"
_WRONG = "wrong-password-1"


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _account(email: str) -> uuid.UUID:
    async with admin_session() as s:
        return (await A.signup(s, email=email, password=_PW, org_name="P")).user_id


def _shape(r: Response) -> tuple[int, str | None]:
    body: dict[str, Any] = r.json() if r.content else {}
    return r.status_code, body.get("code")


async def _fail(
    c: AsyncClient, email: str, times: int, **extra: Any
) -> list[tuple[int, str | None]]:
    return [
        _shape(await c.post("/auth/login", json={"email": email, "password": _WRONG, **extra}))
        for _ in range(times)
    ]


async def _pass_the_wait(bucket: str) -> None:
    async with admin_session() as s:
        await s.execute(
            text(
                "UPDATE auth_login_failures SET not_before = now() - interval '1 second'"
                " WHERE bucket = :b"
            ),
            {"b": bucket},
        )


async def test_an_unknown_address_answers_like_a_known_one() -> None:
    """Observed on 2ac13e4f: the sixth attempt on the known address answered
    423 auth.account_locked, on the unknown one 401: an existence oracle."""
    known = _email()
    await _account(known)
    free = get_settings().auth_login_free_failures
    async with _client() as c:
        seen_known = await _fail(c, known, free + 1)
        seen_unknown = await _fail(c, _email(), free + 1)
    assert seen_known == seen_unknown
    assert seen_known[:free] == [(401, "auth.invalid_credentials")] * free
    assert seen_known[free] == (429, "auth.login_delayed")


async def test_the_owners_device_is_not_slowed_by_an_attacker() -> None:
    email = _email()
    other = _email()
    await _account(email)
    await _account(other)
    free = get_settings().auth_login_free_failures
    async with _client() as c:
        first = await c.post("/auth/login", json={"email": email, "password": _PW})
        assert first.status_code == 200, first.text
        token = first.json()["device_token"]
        assert token
        foreign = (await c.post("/auth/login", json={"email": other, "password": _PW})).json()[
            "device_token"
        ]
        await _fail(c, email, free + 1)
        unrecognised = await c.post("/auth/login", json={"email": email, "password": _PW})
        borrowed = await c.post(
            "/auth/login", json={"email": email, "password": _PW, "device_token": foreign}
        )
        forged = await c.post(
            "/auth/login", json={"email": email, "password": _PW, "device_token": token + "0"}
        )
        owner = await c.post(
            "/auth/login", json={"email": email, "password": _PW, "device_token": token}
        )
    assert _shape(unrecognised) == (429, "auth.login_delayed")
    assert _shape(borrowed) == (429, "auth.login_delayed")
    assert _shape(forged) == (429, "auth.login_delayed")
    assert owner.status_code == 200, owner.text
    # A client that came in on its token keeps it: none is handed out again.
    assert owner.json()["device_token"] is None


async def test_a_passed_wait_admits_and_a_session_clears_the_count() -> None:
    email = _email()
    await _account(email)
    free = get_settings().auth_login_free_failures
    bucket = auth_throttle.identity_bucket(email)
    async with _client() as c:
        await _fail(c, email, free)
        delayed = await c.post("/auth/login", json={"email": email, "password": _PW})
        assert _shape(delayed) == (429, "auth.login_delayed")
        assert (
            0
            < delayed.json()["params"]["retry_after"]
            <= get_settings().auth_login_delay_base_seconds
        )
        await _pass_the_wait(bucket)
        ok = await c.post("/auth/login", json={"email": email, "password": _PW})
        assert ok.status_code == 200, ok.text
        again = await _fail(c, email, free)
    assert again == [(401, "auth.invalid_credentials")] * free


async def test_the_limit_sends_strangers_to_a_known_device_or_a_reset() -> None:
    email = _email()
    await _account(email)
    limit = get_settings().auth_login_failure_limit
    bucket = auth_throttle.identity_bucket(email)
    async with _client() as c:
        token = (await c.post("/auth/login", json={"email": email, "password": _PW})).json()[
            "device_token"
        ]
        await _fail(c, email, 1)
        async with admin_session() as s:
            await s.execute(
                text(
                    "UPDATE auth_login_failures SET failures = :n, not_before = NULL"
                    " WHERE bucket = :b"
                ),
                {"n": limit, "b": bucket},
            )
        stranger = await c.post("/auth/login", json={"email": email, "password": _PW})
        known = await c.post(
            "/auth/login", json={"email": email, "password": _PW, "device_token": token}
        )
        # The known device's session cleared the address's count too.
        after_known = await c.post("/auth/login", json={"email": email, "password": _PW})
    assert _shape(stranger) == (429, "auth.login_needs_known_device")
    assert known.status_code == 200, known.text
    assert after_known.status_code == 200, after_known.text


async def test_a_password_reset_clears_the_address() -> None:
    email = _email()
    uid = await _account(email)
    limit = get_settings().auth_login_failure_limit
    bucket = auth_throttle.identity_bucket(email)
    async with _client() as c:
        await _fail(c, email, 1)
        async with admin_session() as s:
            await s.execute(
                text("UPDATE auth_login_failures SET failures = :n WHERE bucket = :b"),
                {"n": limit, "b": bucket},
            )
        refused = await c.post("/auth/login", json={"email": email, "password": _PW})
        assert _shape(refused) == (429, "auth.login_needs_known_device")
        raw = "reset-" + uuid.uuid4().hex
        async with admin_session() as s:
            await s.execute(
                text(
                    "INSERT INTO password_reset_tokens (id, user_id, token_hash, expires_at)"
                    " VALUES (gen_random_uuid(), :u, :h, now() + interval '10 minutes')"
                ),
                {"u": uid, "h": A._hash_token(raw)},
            )
        reset = await c.post(
            "/auth/reset-password", json={"token": raw, "new_password": "pw-new-strong-456"}
        )
        assert reset.status_code == 204, reset.text
        after = await c.post("/auth/login", json={"email": email, "password": "pw-new-strong-456"})
    assert after.status_code == 200, after.text


def _wrong_totp(secret: str) -> str:
    """A six-digit code no nearby time step accepts."""
    totp = pyotp.TOTP(secret)
    code = "000000"
    while totp.verify(code, valid_window=2):
        code = f"{(int(code) + 7919) % 1_000_000:06d}"
    return code


async def test_a_wrong_second_factor_counts_as_a_failure() -> None:
    """Observed on 2ac13e4f: after four wrong codes with the right password
    the right code answered 200: the wrong codes had charged nothing."""
    email = _email()
    uid = await _account(email)
    async with admin_session() as s:
        secret = M.setup(user=await A.get_user(s, user_id=uid)).secret
    async with admin_session() as s:
        M.activate(user=await A.get_user(s, user_id=uid), totp_code=pyotp.TOTP(secret).now())
    free = get_settings().auth_login_free_failures
    async with _client() as c:
        # The right password on /auth/login only says a second factor is due,
        # and must not clear what the wrong codes charged.
        needs = await c.post("/auth/login", json={"email": email, "password": _PW})
        assert _shape(needs) == (401, "auth.mfa_required")
        wrong = [
            _shape(
                await c.post(
                    "/auth/login-mfa",
                    json={"email": email, "password": _PW, "totp_code": _wrong_totp(secret)},
                )
            )
            for _ in range(free - 1)
        ]
        right = await c.post(
            "/auth/login-mfa",
            json={"email": email, "password": _PW, "totp_code": pyotp.TOTP(secret).now()},
        )
    assert wrong == [(401, "auth.invalid_totp")] * (free - 1)
    assert _shape(right) == (429, "auth.login_delayed")


async def test_a_parallel_burst_gets_no_more_than_the_free_attempts() -> None:
    email = _email()
    await _account(email)
    free = get_settings().auth_login_free_failures
    async with _client() as c:
        answers = await asyncio.gather(
            *(
                c.post("/auth/login", json={"email": email, "password": _WRONG})
                for _ in range(4 * free)
            )
        )
    shapes = [_shape(r) for r in answers]
    assert shapes.count((401, "auth.invalid_credentials")) == free
    assert shapes.count((429, "auth.login_delayed")) == 3 * free


async def test_an_open_session_keeps_refreshing_while_its_address_is_slowed() -> None:
    """Observed on 2ac13e4f: the refresh answered 423 auth.account_locked
    once the address was locked, ending the owner's open session."""
    email = _email()
    await _account(email)
    free = get_settings().auth_login_free_failures
    async with _client() as c:
        session = (await c.post("/auth/login", json={"email": email, "password": _PW})).json()
        slowed = await _fail(c, email, free + 1)
        assert slowed[-1] == (429, "auth.login_delayed")
        refreshed = await c.post("/auth/refresh", json={"refresh_token": session["refresh_token"]})
    assert refreshed.status_code == 200, refreshed.text


async def test_a_login_holds_one_connection_at_a_time() -> None:
    """With two, as many parallel logins as the pool has connections wait on
    each other and answer 500, whatever address they name. Observed on
    b03e38c7: 2 for each of the three."""
    email = _email()
    await _account(email)
    for who, password, expected in (
        (email, _PW, 200),
        (email, _WRONG, 401),
        (_email(), _WRONG, 401),
    ):
        async with _client() as c:
            with peak_connections() as peak:
                r = await c.post("/auth/login", json={"email": who, "password": password})
        assert r.status_code == expected, r.text
        assert peak() == 1
