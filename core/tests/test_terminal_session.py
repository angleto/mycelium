"""The session a person unlocks a terminal with ends at a deadline
(docs/adr/0084).

A web session slides: every refresh mints a row good for another 90 days,
so a copy of it on disk would be a person's credential for good. A
terminal's session carries its family's deadline into every row it rotates
into, and no refresh row and no access token outlives it.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid

import jwt
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from tests_helpers import StepUpTransport

from mycelium_api.main import app
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session
from mycelium_core.errors import AuthError
from mycelium_core.models.auth_tokens import RefreshToken
from mycelium_core.services.auth import login, refresh_session, signup

_PW = "pw-strong-123"


async def _person() -> str:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    async with admin_session() as s:
        await signup(s, email=email, password=_PW, org_name="Terminal")
    return email


async def _row(raw: str) -> RefreshToken:
    h = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    async with admin_session() as s:
        return (
            await s.execute(select(RefreshToken).where(RefreshToken.token_hash == h))
        ).scalar_one()


def _exp(access: str) -> dt.datetime:
    claims = jwt.decode(access, options={"verify_signature": False})
    return dt.datetime.fromtimestamp(claims["exp"], tz=dt.UTC)


@pytest.fixture
def short_deadline(monkeypatch: pytest.MonkeyPatch) -> int:
    """A deadline well inside the access token's hour, so a token that
    ignored it would show."""
    monkeypatch.setattr(get_settings(), "terminal_session_max_seconds", 120)
    return 120


async def test_a_terminal_session_never_outlives_its_deadline(short_deadline: int) -> None:
    email = await _person()
    before = dt.datetime.now(dt.UTC)
    async with admin_session() as s:
        pair = await login(s, email=email, password=_PW, terminal=True)
    first = await _row(pair.refresh_token)
    assert first.family_expires_at is not None
    deadline = first.family_expires_at
    assert before + dt.timedelta(seconds=short_deadline) <= deadline
    assert deadline <= dt.datetime.now(dt.UTC) + dt.timedelta(seconds=short_deadline)
    assert first.expires_at == deadline
    assert _exp(pair.access_token) <= deadline

    # A refresh hands the deadline on: neither the new row nor the new
    # access token gets the 90 days and the hour a web session would.
    async with admin_session() as s:
        rotated = await refresh_session(s, raw_refresh=pair.refresh_token)
    second = await _row(rotated.refresh_token)
    assert second.family_expires_at == deadline
    assert second.expires_at == deadline
    assert _exp(rotated.access_token) <= deadline


async def test_past_its_deadline_a_terminal_session_cannot_be_refreshed() -> None:
    email = await _person()
    async with admin_session() as s:
        pair = await login(s, email=email, password=_PW, terminal=True)
    h = hashlib.sha256(pair.refresh_token.encode("utf-8")).hexdigest()
    past = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
    async with admin_session() as s:
        row = (
            await s.execute(select(RefreshToken).where(RefreshToken.token_hash == h))
        ).scalar_one()
        row.family_expires_at = past
        row.expires_at = past
    with pytest.raises(AuthError):
        async with admin_session() as s:
            await refresh_session(s, raw_refresh=pair.refresh_token)


async def test_a_web_session_still_slides() -> None:
    email = await _person()
    async with admin_session() as s:
        pair = await login(s, email=email, password=_PW)
    async with admin_session() as s:
        rotated = await refresh_session(s, raw_refresh=pair.refresh_token)
    row = await _row(rotated.refresh_token)
    assert row.family_expires_at is None
    assert row.expires_at > dt.datetime.now(dt.UTC) + dt.timedelta(days=89)


async def test_the_login_endpoint_opens_a_terminal_session(short_deadline: int) -> None:
    email = await _person()
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        r = await c.post("/auth/login", json={"email": email, "password": _PW, "terminal": True})
        assert r.status_code == 200, r.text
        body = r.json()
        # Ending it is the ordinary logout: the access token and the family.
        out = await c.post(
            "/auth/logout",
            headers={"Authorization": f"Bearer {body['token']}"},
            json={"refresh_token": body["refresh_token"]},
        )
        assert out.status_code == 204
        again = await c.post("/auth/refresh", json={"refresh_token": body["refresh_token"]})
        assert again.status_code == 401
        me = await c.get("/auth/me", headers={"Authorization": f"Bearer {body['token']}"})
        assert me.status_code == 401
    row = await _row(body["refresh_token"])
    assert row.family_expires_at is not None
    assert _exp(body["token"]) <= row.family_expires_at
