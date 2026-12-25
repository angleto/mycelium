"""W1b (DB-backed): TOTP MFA enrolment, gated login, backup codes, disable, and
a code that is accepted once (task 130afcb6).
"""

from __future__ import annotations

import uuid

import pyotp
import pytest

from mycelium_core.db import admin_session
from mycelium_core.errors import AuthError, ConflictError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import auth as A
from mycelium_core.services import mfa as M

_PASSWORD = "pw-strong-123"


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


class _Clock:
    """The step the server is in, moved by the test."""

    step = 60_000_000


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    held = _Clock()
    monkeypatch.setattr(M, "_step_now", lambda: held.step)
    return held


async def _enabled(clock: _Clock, email: str, uid: uuid.UUID) -> tuple[pyotp.TOTP, list[str]]:
    """The second factor enabled with the code of the step before this one."""
    async with admin_session() as db:
        totp = pyotp.TOTP(M.setup(user=await A.get_user(db, user_id=uid)).secret)
    async with admin_session() as db:
        user = await A.get_user(db, user_id=uid)
        code = totp.generate_otp(clock.step - 1)
        return totp, (await M.activate(db, user=user, totp_code=code)).backup_codes


async def _account() -> tuple[str, uuid.UUID]:
    email = _email()
    async with admin_session() as db:
        made = await A.signup(db, email=email, password=_PASSWORD, org_name="P")
    return email, made.user_id


async def _signs_in(email: str, code: str) -> bool:
    """Whether ``code`` signs in; a refusal is the one of a wrong code."""
    try:
        await A.login_mfa(email=email, password=_PASSWORD, totp_code=code)
    except AuthError as refused:
        assert refused.code == MessageCode.AUTH_INVALID_TOTP
        return False
    return True


async def test_a_code_signs_in_once(clock: _Clock) -> None:
    """On 9d0e5dbe the second login with a code passed, and so did one with the
    code of the step before."""
    email, uid = await _account()
    totp, backup = await _enabled(clock, email, uid)
    now = totp.generate_otp(clock.step)
    assert await _signs_in(email, now)
    assert not await _signs_in(email, now)
    assert not await _signs_in(email, totp.generate_otp(clock.step - 1))
    clock.step += 1
    assert not await _signs_in(email, now), "still inside the window"
    assert await _signs_in(email, totp.generate_otp(clock.step))
    assert await _signs_in(email, backup[0]) and not await _signs_in(email, backup[0])


async def test_a_phone_a_step_ahead_signs_in_with_each_of_its_codes(clock: _Clock) -> None:
    email, uid = await _account()
    totp, _ = await _enabled(clock, email, uid)
    for _ in range(3):
        assert await _signs_in(email, totp.generate_otp(clock.step + 1))
        clock.step += 1


async def test_the_code_that_enables_or_signs_in_does_nothing_else(clock: _Clock) -> None:
    email, uid = await _account()
    totp, _ = await _enabled(clock, email, uid)
    assert not await _signs_in(email, totp.generate_otp(clock.step - 1)), "it enabled the factor"
    used = totp.generate_otp(clock.step)
    assert await _signs_in(email, used)
    async with admin_session() as db:
        with pytest.raises(AuthError) as refused:
            await M.disable(db, user=await A.get_user(db, user_id=uid), code=used)
    assert refused.value.code == MessageCode.AUTH_INVALID_TOTP
    async with admin_session() as db:
        user = await A.get_user(db, user_id=uid)
        await M.disable(db, user=user, code=totp.generate_otp(clock.step + 1))
        assert not M.status(user).enabled


async def test_a_new_secret_starts_with_no_step_spent(clock: _Clock) -> None:
    """The old secret spent a step ahead of the one the new one is enabled in."""
    email, uid = await _account()
    totp, _ = await _enabled(clock, email, uid)
    async with admin_session() as db:
        user = await A.get_user(db, user_id=uid)
        await M.disable(db, user=user, code=totp.generate_otp(clock.step + 1))
    again, _ = await _enabled(clock, email, uid)
    assert await _signs_in(email, again.generate_otp(clock.step))


async def test_totp_enrolment_gated_login_backup_and_disable(clock: _Clock) -> None:
    email = _email()
    async with admin_session() as db:
        r = await A.signup(db, email=email, password="pw-strong-123", org_name="P")
    uid = r.user_id

    # setup -> pending secret
    async with admin_session() as db:
        s = M.setup(user=await A.get_user(db, user_id=uid))
        secret = s.secret
    async with admin_session() as db:
        assert M.status(await A.get_user(db, user_id=uid)).pending is True

    # activate with a live TOTP code -> 10 backup codes
    async with admin_session() as db:
        res = await M.activate(
            db,
            user=await A.get_user(db, user_id=uid),
            totp_code=pyotp.TOTP(secret).generate_otp(clock.step - 1),
        )
    assert len(res.backup_codes) == 10
    async with admin_session() as db:
        assert M.status(await A.get_user(db, user_id=uid)).enabled is True

    # re-setup is refused while enabled
    async with admin_session() as db:
        with pytest.raises(ConflictError):
            M.setup(user=await A.get_user(db, user_id=uid))

    # plain login now demands MFA
    with pytest.raises(AuthError):
        await A.login(email=email, password="pw-strong-123")

    # login-mfa with a TOTP code works
    assert await A.login_mfa(
        email=email,
        password="pw-strong-123",
        totp_code=pyotp.TOTP(secret).generate_otp(clock.step),
    )

    # a wrong code is rejected
    with pytest.raises(AuthError):
        await A.login_mfa(email=email, password="pw-strong-123", totp_code="000000")

    # a backup code works once and is then consumed
    backup = res.backup_codes[0]
    assert await A.login_mfa(email=email, password="pw-strong-123", totp_code=backup)
    async with admin_session() as db:
        assert M.status(await A.get_user(db, user_id=uid)).backup_codes_remaining == 9
        with pytest.raises(AuthError):
            await A.login_mfa(email=email, password="pw-strong-123", totp_code=backup)

    # disable requires a valid factor; afterwards plain login works
    async with admin_session() as db:
        await M.disable(
            db,
            user=await A.get_user(db, user_id=uid),
            code=pyotp.TOTP(secret).generate_otp(clock.step + 1),
        )
    async with admin_session() as db:
        assert M.status(await A.get_user(db, user_id=uid)).enabled is False
        assert await A.login(email=email, password="pw-strong-123")
