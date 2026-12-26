"""TOTP MFA + backup codes (W1b; ported from bitvision_phoenix,
adapted to Mycelium's DomainError + i18n; ADR-0024).

Enrolment: ``setup`` mints a pending secret; ``activate`` verifies a
code, stamps ``mfa_enabled_at`` and returns 10 one-shot backup codes
(stored as argon2 hashes). ``/auth/login`` returns 401
``auth.mfa_required`` when MFA is active; the SPA pivots to
``/auth/login-mfa``. QR rendering is an adapter concern (api), not
here.
"""

from __future__ import annotations

import datetime as dt
import secrets
import string
import time
from dataclasses import dataclass

import pyotp
from pyotp.utils import strings_equal
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core import device_trust
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session
from mycelium_core.errors import AuthError, ConflictError, DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.user import User
from mycelium_core.security import hash_password, verify_password
from mycelium_core.services import auth_throttle

_ALPHABET = string.ascii_uppercase + string.digits
_BACKUP_LEN = 8
_BACKUP_COUNT = 10
_STEP_SECONDS = 30
# TOTP verification window in steps; 1 absorbs typical clock skew.
_TOTP_WINDOW = 1


def _gen_backup_code() -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(_BACKUP_LEN))


def _step_now() -> int:
    return int(time.time()) // _STEP_SECONDS


async def _hold(session: AsyncSession, user: User) -> None:
    """Read ``user`` again and hold it until the transaction ends: two requests
    at once with one code both found it unused (measured on 9d0e5dbe)."""
    await session.refresh(user, with_for_update={"key_share": True})


def _accept_totp(user: User, code: str) -> bool:
    """Accept a TOTP once. A code is good for its step and the ones beside it,
    about 90 seconds, so whoever saw it typed could use it again after its
    owner (RFC 6238, section 5.2). The steps before it are spent with it: the
    clock of an authenticator does not go back. Every step is compared, spent
    or not, so that the time does not tell a used code from a wrong one."""
    if not user.mfa_secret:
        return False
    totp, now = pyotp.TOTP(user.mfa_secret), _step_now()
    matching = [
        step
        for step in range(now - _TOTP_WINDOW, now + _TOTP_WINDOW + 1)
        if strings_equal(totp.generate_otp(step), code.strip())
    ]
    unspent = [s for s in matching if user.mfa_last_step is None or s > user.mfa_last_step]
    if not unspent:
        return False
    user.mfa_last_step = unspent[0]
    return True


def _consume_backup_code(user: User, code: str) -> bool:
    hashes = user.backup_codes_hash or []
    if not hashes:
        return False
    normalized = code.strip().upper()
    for i, h in enumerate(hashes):
        if verify_password(normalized, h):
            # Reassign a new list: SQLAlchemy ARRAY mutation tracking
            # does not see in-place edits.
            user.backup_codes_hash = hashes[:i] + hashes[i + 1 :]
            return True
    return False


async def spend_code(session: AsyncSession, *, user: User, code: str) -> None:
    """Let ``code``, a TOTP or a backup code, through once, or refuse it. The
    refusal is one, whether the code is wrong or already used."""
    await _hold(session, user)
    if not (_accept_totp(user, code) or _consume_backup_code(user, code)):
        raise AuthError(MessageCode.AUTH_INVALID_TOTP)
    await session.flush()


@dataclass(frozen=True, slots=True)
class MfaStatus:
    enabled: bool
    pending: bool
    enabled_at: dt.datetime | None
    backup_codes_remaining: int


@dataclass(frozen=True, slots=True)
class MfaSetup:
    provisioning_uri: str
    secret: str


@dataclass(frozen=True, slots=True)
class MfaActivated:
    backup_codes: list[str]
    enabled_at: dt.datetime


def status(user: User) -> MfaStatus:
    return MfaStatus(
        enabled=user.mfa_enabled_at is not None,
        pending=user.mfa_secret is not None and user.mfa_enabled_at is None,
        enabled_at=user.mfa_enabled_at,
        backup_codes_remaining=len(user.backup_codes_hash or []),
    )


async def setup(session: AsyncSession, *, user: User) -> MfaSetup:
    """Start (or restart) enrolment. Refuses if MFA is already active
    (disable first), as read once the account is held: a setup that had read it
    before an activation and wrote after left the second factor on with a
    secret that nobody had confirmed (measured on 30c94085). Mutates the
    ORM-attached ``user``; the caller's session context flushes/commits."""
    await _hold(session, user)
    if user.mfa_enabled_at is not None:
        raise ConflictError(MessageCode.AUTH_MFA_ALREADY_ENABLED)
    secret = pyotp.random_base32()
    user.mfa_secret = secret
    user.mfa_last_step = None
    user.backup_codes_hash = None
    uri = pyotp.TOTP(secret).provisioning_uri(
        name=user.email, issuer_name=get_settings().mfa_issuer
    )
    return MfaSetup(provisioning_uri=uri, secret=secret)


async def activate(session: AsyncSession, *, user: User, totp_code: str) -> MfaActivated:
    await _hold(session, user)
    if user.mfa_enabled_at is not None:
        raise ConflictError(MessageCode.AUTH_MFA_ALREADY_ENABLED)
    if user.mfa_secret is None:
        raise DomainError(MessageCode.AUTH_MFA_SETUP_REQUIRED)
    if not _accept_totp(user, totp_code):
        raise AuthError(MessageCode.AUTH_INVALID_TOTP)
    plain = [_gen_backup_code() for _ in range(_BACKUP_COUNT)]
    user.backup_codes_hash = [hash_password(c) for c in plain]
    enabled_at = dt.datetime.now(dt.UTC)
    user.mfa_enabled_at = enabled_at
    return MfaActivated(backup_codes=plain, enabled_at=enabled_at)


async def disable(*, user: User, code: str, device_token: str | None = None) -> None:
    """Disable MFA. Requires a currently-valid TOTP or backup code so a
    hijacked session cannot silently lower the account's security.

    The attempt is charged to the count of the account's failed logins before
    the code is looked at (docs/adr/0128, point 7). Uncharged, one session took
    thirty wrong codes in a row and each cost ten slow hashes (measured on
    0761f71f). Unlike the login's, a right code clears nothing: whoever holds
    a session can turn a second factor of their own on and off, and would have
    had as many password guesses as they liked.

    Opens its own sessions, one after the other: call it holding none."""
    if user.mfa_enabled_at is None:
        raise DomainError(MessageCode.AUTH_MFA_NOT_ENABLED)
    await auth_throttle.admit_login(
        *auth_throttle.login_buckets(
            email=user.email,
            account=auth_throttle.LoginAccount(user.id, user.password_hash),
            device=device_trust.read(device_token),
        )
    )
    async with admin_session() as session:
        held = await session.get_one(User, user.id)
        await spend_code(session, user=held, code=code)
        held.mfa_secret = None
        held.mfa_last_step = None
        held.mfa_enabled_at = None
        held.backup_codes_hash = None
