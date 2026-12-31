"""Which refusals are about the access token, for the page, the terminal and
the server (task 94ff5299).

Both clients renew the session on those, and send the request again. On any
other 401 they must not: a wrong code to turn the second factor off went twice
from the page, which counted as two attempts (measured on 30c94085). Each has
its set of codes, and the server has the codes: a new one is put on its side
here, or the test fails."""

from __future__ import annotations

import ast
import datetime as dt
import pathlib
import re
import uuid
from typing import Any

import jwt
import pytest
from httpx import ASGITransport, AsyncClient

from mycelium_api.main import app
from mycelium_cli.http import _TOKEN_REFUSED
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session
from mycelium_core.i18n import MessageCode
from mycelium_core.models.user import User
from mycelium_core.services import auth

_ROOT = pathlib.Path(__file__).resolve().parents[2]

#: Another access token would be let through: renew, and send again.
ABOUT_THE_TOKEN = {
    MessageCode.AUTH_TOKEN_INVALID,  # expired, not ours, or its account is gone
    MessageCode.AUTH_TOKEN_REVOKED,  # its session has ended
    MessageCode.AUTH_TOKEN_NO_SUB,  # it names nobody
}
#: Another access token would change nothing.
ABOUT_THE_REQUEST = {
    # What was typed or followed.
    MessageCode.AUTH_INVALID_CREDENTIALS,
    MessageCode.AUTH_MFA_REQUIRED,
    MessageCode.AUTH_INVALID_TOTP,
    MessageCode.AUTH_VERIFICATION_TOKEN_INVALID,
    MessageCode.AUTH_RESET_TOKEN_INVALID,
    # A header that did not arrive: both clients always send it.
    MessageCode.AUTH_MISSING_BEARER,
    MessageCode.AUTH_WORKSPACE_REQUIRED,
    # A credential that is not a session's, and that nothing renews.
    MessageCode.AGENT_TOKEN_INVALID,
    MessageCode.CAPABILITY_TOKEN_INVALID,
    MessageCode.REPORT_INTAKE_TOKEN_INVALID,
    MessageCode.REPORT_INTAKE_PAIRING_INVALID,
    MessageCode.REPORT_INTAKE_SOURCE_REVOKED,
    # The signature of a delivery.
    MessageCode.PAYMENT_CONNECTOR_SIGNATURE_INVALID,
    # A machine or methods credential that names no person is not fixed by renewing.
    MessageCode.METHODS_NO_PERSON,
}


def _codes_refused_with_401() -> set[MessageCode]:
    codes: set[MessageCode] = set()
    for package in ("api", "core"):
        for source in (_ROOT / package / "src").rglob("*.py"):
            for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
                if (
                    not isinstance(node, ast.Call)
                    or ast.unparse(node.func).split(".")[-1] != "AuthError"
                ):
                    continue
                named = ast.unparse(node.args[0])
                assert named.startswith("MessageCode."), f"{source}:{node.lineno}: {named}"
                codes.add(MessageCode[named.removeprefix("MessageCode.")])
    return codes


def test_every_refusal_has_a_code() -> None:
    """What the page makes of one without: it was a proxy's. The answers of
    ``POST /notes/quick-create``, three literal sentences, had none on 30c94085."""
    bare = [
        f"{source}:{number}"
        for source in (_ROOT / "api" / "src").rglob("*.py")
        for number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1)
        if re.search(r"HTTP_401_|status_code ?= ?401", line)
    ]
    assert not bare


def test_every_refusal_is_known_for_what_it_is_about() -> None:
    assert not ABOUT_THE_TOKEN & ABOUT_THE_REQUEST
    assert _codes_refused_with_401() == ABOUT_THE_TOKEN | ABOUT_THE_REQUEST


def test_the_page_and_the_terminal_renew_on_the_same_refusals() -> None:
    page = (_ROOT / "web" / "src" / "api" / "client.ts").read_text(encoding="utf-8")
    found = re.search(r"const TOKEN_REFUSED\b[^=]*= new Set\(\[(.*?)\]\)", page, re.DOTALL)
    assert found is not None
    assert set(re.findall(r"'([^']+)'", found.group(1))) == ABOUT_THE_TOKEN
    assert _TOKEN_REFUSED == ABOUT_THE_TOKEN


def _signed(claims: dict[str, Any]) -> str:
    s = get_settings()
    return jwt.encode(claims, s.jwt_secret, algorithm=s.jwt_alg)


@pytest.mark.parametrize(
    "case",
    ["expired", "not ours", "no subject", "no session", "session ended", "account closed"],
)
async def test_a_bearer_turned_down_is_answered_with_one_of_them(case: str) -> None:
    email = f"p-{uuid.uuid4().hex}@example.test"
    async with admin_session() as db:
        person = await auth.signup(db, email=email, password="pw-strong-123", org_name="P")
    pair = await auth.login(email=email, password="pw-strong-123")
    s = get_settings()
    claims = jwt.decode(pair.access_token, s.jwt_secret, algorithms=[s.jwt_alg])
    token = pair.access_token
    match case:
        case "expired":
            token = _signed(claims | {"exp": dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)})
        case "not ours":
            token = jwt.encode(
                claims, "another secret, as long as the first one", algorithm=s.jwt_alg
            )
        case "no subject":
            token = _signed({k: v for k, v in claims.items() if k != "sub"})
        case "no session":
            token = _signed({k: v for k, v in claims.items() if k != "rid"})
        case "account closed":
            async with admin_session() as db:
                (await db.get_one(User, person.user_id)).is_active = False
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        bearer = {"Authorization": f"Bearer {token}"}
        if case == "session ended":
            body = {"refresh_token": pair.refresh_token}
            assert (await c.post("/auth/logout", json=body, headers=bearer)).status_code < 300
        refused = await c.get("/auth/me", headers=bearer)
        without = await c.get("/auth/me")
    assert (refused.status_code, refused.json()["code"] in ABOUT_THE_TOKEN) == (401, True)
    assert (without.status_code, without.json()["code"]) == (401, MessageCode.AUTH_MISSING_BEARER)


async def test_the_route_of_an_agent_alone_gives_a_code_too() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        refused = [
            await c.post("/notes/quick-create", json={"text": "x"}, headers=headers)
            for headers in ({}, {"Authorization": "Bearer mycelium_at_unknown"})
        ]
    assert [(r.status_code, r.json().get("code")) for r in refused] == [
        (401, MessageCode.AUTH_MISSING_BEARER),
        (401, MessageCode.AGENT_TOKEN_INVALID),
    ]
