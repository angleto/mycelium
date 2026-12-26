"""W1b (DB-backed): email verification, password reset, JWT revocation.

Ported from bitvision_phoenix, adapted to Mycelium's DomainError + i18n.
The SystemMailer seam is replaced by a capturing fake so the one-shot
token (which only ever leaves via email) can be asserted.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session
from mycelium_core.errors import AuthError
from mycelium_core.i18n import MessageCode
from mycelium_core.security import decode_token
from mycelium_core.services import auth as A
from mycelium_core.services.mailer import LogMailer, OutboundEmail, set_mailer


class _FakeMailer:
    def __init__(self) -> None:
        self.sent: list[OutboundEmail] = []

    async def send(self, message: OutboundEmail) -> None:
        self.sent.append(message)


def _token(body: str, path: str) -> str:
    m = re.search(rf"/{path}#token=(\S+)", body)
    assert m is not None
    return m.group(1)


async def _with_its_mail(ask: Callable[..., Awaitable[None]], **asked: Any) -> None:
    """Ask, then do what the request leaves for after its answer."""
    left: list[tuple[Any, ...]] = []
    await ask(**asked, after=lambda *work: left.append(work))
    for run, *arguments in left:
        await run(*arguments)


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def test_verify_reset_revoke(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeMailer()
    set_mailer(fake)
    try:
        monkeypatch.setattr(get_settings(), "require_email_verification", True)
        email = _email()

        async with admin_session() as db:
            r = await A.signup(db, email=email, password="pw-strong-123", org_name="P")
        assert r.token is None
        assert r.email_verification_required is True

        # No login until the email is verified, refused like a wrong password.
        with pytest.raises(AuthError) as refused:
            await A.login(email=email, password="pw-strong-123")
        assert refused.value.code is MessageCode.AUTH_INVALID_CREDENTIALS

        raw = _token(fake.sent[-1].body, "verify-email")
        async with admin_session() as db:
            assert await A.verify_email(db, raw_token=raw)
        # One-shot: a used token is rejected.
        async with admin_session() as db:
            with pytest.raises(AuthError):
                await A.verify_email(db, raw_token=raw)
        # Verified -> login works.
        assert await A.login(email=email, password="pw-strong-123")

        # Password reset.
        await _with_its_mail(A.request_password_reset, email=email, ip="1.2.3.4")
        rraw = _token(fake.sent[-1].body, "reset-password")
        async with admin_session() as db:
            await _with_its_mail(
                A.reset_password, session=db, raw_token=rraw, new_password="new-strong-456"
            )
        with pytest.raises(AuthError):
            await A.login(email=email, password="pw-strong-123")
        assert await A.login(email=email, password="new-strong-456")
        # Reset token is single-use.
        async with admin_session() as db:
            with pytest.raises(AuthError):
                await _with_its_mail(
                    A.reset_password, session=db, raw_token=rraw, new_password="z-strong-789"
                )

        # An access token revoked by its jti, idempotent, while its session stays open.
        pair = await A.login(email=email, password="new-strong-456")
        claims = decode_token(pair.access_token)
        exp = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
        for _ in range(2):
            async with admin_session() as db:
                await A.revoke_token(
                    db,
                    jti=uuid.UUID(claims["jti"]),
                    expires_at=exp,
                    subject_id=r.user_id,
                    revoked_by=r.user_id,
                )
        async with admin_session() as db:
            with pytest.raises(AuthError):
                await A.require_open_session(db, claims=claims)
        renewed = decode_token(
            (await A.refresh_session(raw_refresh=pair.refresh_token)).access_token
        )
        async with admin_session() as db:
            await A.require_open_session(db, claims=renewed)

        # Enumeration-safe: unknown address is silent (no raise).
        await _with_its_mail(A.request_password_reset, email="nobody@example.test")
        await _with_its_mail(A.resend_verification, email="nobody@example.test")
    finally:
        set_mailer(LogMailer())
