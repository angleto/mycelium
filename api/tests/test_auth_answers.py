"""What the /auth routes answer when something is wrong with the request, and
what the answer lets a caller deduce (task b77eb11c; signup, task f5a8f50a; a
secret presented twice at the same instant, task 222d4ff8; what a closed session
is still good for, task 8fe7ee83).

Observed on 983e654b, each test: the refresh token used twice took 2
connections; the strings that are no text and the numbers JSON cannot write
were answered 500; a disabled account was answered with no password check; the
two mail routes, and signup, looked the address up and sent the mail before they
answered.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any

import pyotp
import pytest
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import Select, event, select, text
from tests_helpers import peak_connections

from mycelium_api import deps
from mycelium_api.main import app
from mycelium_core import db
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, get_engine
from mycelium_core.models.auth_tokens import (
    EmailVerificationToken,
    PasswordResetToken,
    RefreshToken,
)
from mycelium_core.models.user import User
from mycelium_core.security import create_access_token
from mycelium_core.services import auth, mfa
from mycelium_core.services.mailer import LogMailer, OutboundEmail, set_mailer

_PASSWORD = "pw-strong-123"
_CHANGED = "pw-strong-456"
_CHANGED_AGAIN = "pw-strong-789"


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


def _row_of(raw_refresh: str) -> Select[tuple[RefreshToken]]:
    token_hash = hashlib.sha256(raw_refresh.encode()).hexdigest()
    return select(RefreshToken).where(RefreshToken.token_hash == token_hash)


async def _stopped(n: int) -> None:
    """Waits until that many requests are stopped by another's lock."""
    async with asyncio.timeout(60):
        while True:
            async with admin_session() as s:
                waiting = await s.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                        "AND datname = current_database()"
                    )
                )
            if waiting == n:
                return
            await asyncio.sleep(0.05)


@contextlib.asynccontextmanager
async def _held(row: Select[Any]) -> AsyncIterator[Callable[[int], Awaitable[None]]]:
    """Holds ``row``, so that whoever writes it stops there, and hands a wait
    for that many requests to be stopped: they meet between reading a secret and
    spending it every time, not when the machine happens to let them."""
    async with admin_session() as holder:
        await holder.execute(row.with_for_update())
        yield _stopped


@pytest.mark.parametrize("together", [2, 5])
async def test_one_refresh_token_opens_one_session(together: int) -> None:
    """Each of the requests got a pair on fceaa2c8, and every pair went on
    working: whoever had a copy of the token had a session of their own."""
    email, _ = await _person()
    token = (await auth.login(email=email, password=_PASSWORD)).refresh_token
    async with _client() as c:

        async def refresh(raw: str) -> Response:
            return await c.post("/auth/refresh", json={"refresh_token": raw})

        async with asyncio.TaskGroup() as group:
            async with _held(_row_of(token)) as stopped:
                asked = [group.create_task(refresh(token)) for _ in range(together)]
                await stopped(together)
        answers = [task.result() for task in asked]
        assert sorted(r.status_code for r in answers) == [200] + [401] * (together - 1)
        won = next(r for r in answers if r.status_code == 200)
        # The others were a reuse, so the pair that was given ends with the family.
        assert (await refresh(won.json()["refresh_token"])).status_code == 401


async def test_a_session_renewed_while_its_family_closes_ends_too() -> None:
    """The token of the renewal was not among the rows the closing read, and
    went on working on fceaa2c8."""
    email, _ = await _person()
    spent = (await auth.login(email=email, password=_PASSWORD)).refresh_token
    async with _client() as c:

        async def refresh(raw: str) -> Response:
            return await c.post("/auth/refresh", json={"refresh_token": raw})

        current = (await refresh(spent)).json()["refresh_token"]
        async with asyncio.TaskGroup() as group:
            async with _held(_row_of(current)) as stopped:
                renewal = group.create_task(refresh(current))
                await stopped(1)
                reuse = group.create_task(refresh(spent))
                await stopped(2)
        assert (renewal.result().status_code, reuse.result().status_code) == (200, 401)
        assert (await refresh(renewal.result().json()["refresh_token"])).status_code == 401


async def _link(user_id: uuid.UUID, kind: type[EmailVerificationToken | PasswordResetToken]) -> str:
    raw = uuid.uuid4().hex
    async with admin_session() as s:
        s.add(
            kind(
                user_id=user_id,
                token_hash=hashlib.sha256(raw.encode()).hexdigest(),
                expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1),
            )
        )
    return raw


@pytest.mark.parametrize(
    "secret", ["verification link", "reset link", "backup code", "one-time code"]
)
async def test_a_secret_good_for_one_use_is_used_once(
    secret: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both requests were let in on 9d0e5dbe: two sessions from one link or one
    code, or two passwords, the last written being the account's."""
    monkeypatch.setattr(mfa, "_step_now", lambda: 60_000_000)
    email, user_id = await _person()
    if secret == "verification link":
        path, token = "/auth/verify-email", await _link(user_id, EmailVerificationToken)
        bodies = [{"token": token}] * 2
    elif secret == "reset link":
        path, token = "/auth/reset-password", await _link(user_id, PasswordResetToken)
        bodies = [{"token": token, "new_password": f"pw-strong-{n}"} for n in (456, 789)]
    else:
        path = "/auth/login-mfa"
        async with admin_session() as s:
            user = await s.get_one(User, user_id)
            totp = pyotp.TOTP((await mfa.setup(s, user=user)).secret)
            await s.flush()
            first = totp.generate_otp(59_999_999)
            backup = (await mfa.activate(s, user=user, totp_code=first)).backup_codes
        code = backup[0] if secret == "backup code" else totp.generate_otp(60_000_000)
        bodies = [{"email": email, "password": _PASSWORD, "totp_code": code}] * 2
    async with _client() as c, asyncio.TaskGroup() as group:
        async with _held(select(User).where(User.id == user_id)) as stopped:
            asked = [group.create_task(c.post(path, json=body)) for body in bodies]
            await stopped(2)
        codes_seen = sorted([(await task).status_code for task in asked])
    assert codes_seen[0] < 300 and codes_seen[1] == 401, codes_seen


async def test_one_code_signs_in_or_disables_the_second_factor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same code, at the same instant, on the two routes that take one."""
    monkeypatch.setattr(mfa, "_step_now", lambda: 60_000_000)
    email, user_id = await _person()
    token = (await auth.login(email=email, password=_PASSWORD)).access_token
    async with admin_session() as s:
        user = await s.get_one(User, user_id)
        totp = pyotp.TOTP((await mfa.setup(s, user=user)).secret)
        await s.flush()
        await mfa.activate(s, user=user, totp_code=totp.generate_otp(59_999_999))
    code = totp.generate_otp(60_000_000)
    login = {"email": email, "password": _PASSWORD, "totp_code": code}
    bearer = {"Authorization": f"Bearer {token}"}
    async with _client() as c, asyncio.TaskGroup() as group:
        async with _held(select(User).where(User.id == user_id)) as stopped:
            asked = [
                group.create_task(c.post("/auth/login-mfa", json=login)),
                group.create_task(c.post("/mfa/disable", json={"code": code}, headers=bearer)),
            ]
            await stopped(2)
        seen = sorted([(await task).status_code for task in asked])
    assert seen[0] < 300 and seen[1] == 401, seen


# ---- a session that has ended --------------------------------------------


def _bearer(pair: auth.TokenPair) -> dict[str, str]:
    return {"Authorization": f"Bearer {pair.access_token}"}


async def _reset(
    c: AsyncClient, user_id: uuid.UUID, new_password: str, *, link: str | None = None
) -> Response:
    raw = link or await _link(user_id, PasswordResetToken)
    return await c.post("/auth/reset-password", json={"token": raw, "new_password": new_password})


async def _alive(c: AsyncClient, pair: auth.TokenPair) -> tuple[bool, bool]:
    """Whether the access token is still accepted, and whether the refresh token
    renews. In this order: a renewal spends the second."""
    me = await c.get("/auth/me", headers=_bearer(pair))
    renewed = await c.post("/auth/refresh", json={"refresh_token": pair.refresh_token})
    assert {me.status_code, renewed.status_code} <= {200, 401}, (me.text, renewed.text)
    return me.status_code == 200, renewed.status_code == 200


async def test_a_password_reset_ends_every_session_of_the_account_and_no_other() -> None:
    """All four were alive after the reset on 445d4774, and a renewal lasts 90
    days from its last use: whoever had copied a session kept it."""
    (email, user_id), (other, _) = await _person(), await _person()
    web = await auth.login(email=email, password=_PASSWORD)
    terminal = await auth.login(email=email, password=_PASSWORD, terminal=True)
    bystander = await auth.login(email=other, password=_PASSWORD)
    async with _client() as c:
        assert (await _reset(c, user_id, _CHANGED)).status_code == 204
        assert await _alive(c, web) == (False, False)
        assert await _alive(c, terminal) == (False, False)
        assert await _alive(c, bystander) == (True, True)
        # From a device the account never saw, at the first attempt.
        login = await c.post("/auth/login", json={"email": email, "password": _CHANGED})
        assert login.status_code == 200, login.text
        fresh = auth.TokenPair(login.json()["token"], login.json()["refresh_token"])
        assert await _alive(c, fresh) == (True, True)


async def test_a_reset_with_a_second_factor_lets_its_owner_back_in() -> None:
    email, user_id = await _person()
    async with admin_session() as s:
        user = await s.get_one(User, user_id)
        seed = (await mfa.setup(s, user=user)).secret
        await s.flush()
        activated = await mfa.activate(s, user=user, totp_code=pyotp.TOTP(seed).now())
        codes = activated.backup_codes
    body = {"email": email, "password": _CHANGED, "totp_code": codes[0]}
    async with _client() as c:
        assert (await _reset(c, user_id, _CHANGED)).status_code == 204
        assert (await c.post("/auth/login-mfa", json=body)).status_code == 200


@pytest.mark.parametrize("ended_by", ["logout", "reuse"])
async def test_an_access_token_ends_with_its_session(ended_by: str) -> None:
    """The register of revoked tokens knew the one presented at logout: another
    of the same session, and all of them after a theft, lasted out their hour."""
    email, _ = await _person()
    first = await auth.login(email=email, password=_PASSWORD)
    second = await auth.refresh_session(raw_refresh=first.refresh_token)
    async with _client() as c:
        for pair in (first, second):
            assert (await c.get("/auth/me", headers=_bearer(pair))).status_code == 200
        if ended_by == "logout":
            body = {"refresh_token": second.refresh_token}
            out = await c.post("/auth/logout", headers=_bearer(second), json=body)
            assert out.status_code == 204
        else:
            body = {"refresh_token": first.refresh_token}
            assert (await c.post("/auth/refresh", json=body)).status_code == 401
        for pair in (first, second):
            assert (await c.get("/auth/me", headers=_bearer(pair))).status_code == 401


async def test_a_token_that_names_no_session_is_renewed_like_an_expired_one() -> None:
    """What people hold when this is deployed: refused, and never with a 500."""
    email, user_id = await _person()
    pair = await auth.login(email=email, password=_PASSWORD)
    for extra in (None, {"rid": None}, {"rid": 7}, {"rid": "x"}, {"rid": str(uuid.uuid4())}):
        old = create_access_token(user_id=str(user_id), extra=extra)
        async with _client() as c:
            me = await c.get("/auth/me", headers={"Authorization": f"Bearer {old}"})
        assert me.status_code == 401, (extra, me.text)
    async with _client() as c:
        assert await _alive(c, pair) == (True, True)


async def test_every_route_that_takes_a_session_refuses_one_that_ended() -> None:
    """Read from the application, so that a route which checks its bearer by
    itself is in it from the day it is written."""

    def asked_by(dependant: Dependant) -> Iterator[object]:
        yield dependant.call
        for needed in dependant.dependencies:
            yield from asked_by(needed)

    takes = [
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute) and deps._bearer_token in asked_by(route.dependant)
        for method in sorted(route.methods)
    ]
    streams = ("PUT", "/notes/{note_id}/parts/{part_id}/body/stream")
    assert streams in takes and ("GET", "/auth/me") in takes and len(takes) > 500
    email, _ = await _person()
    pair = await auth.login(email=email, password=_PASSWORD)
    async with _client() as c:
        body = {"refresh_token": pair.refresh_token}
        assert (await c.post("/auth/logout", headers=_bearer(pair), json=body)).status_code == 204
        open_ = []
        for method, path in takes:
            url = "/".join(str(uuid.uuid4()) if p.startswith("{") else p for p in path.split("/"))
            headers = {**_bearer(pair), "X-Workspace-Id": str(uuid.uuid4())}
            answer = await c.request(method, url, headers=headers)
            if answer.status_code != 401:
                open_.append((method, path, answer.status_code))
    # Signing out of a session already closed says so again, and reads nothing.
    assert open_ == [("POST", "/auth/logout", 204)]


@pytest.mark.parametrize("first", ["renewal", "reset"])
async def test_a_renewal_in_flight_leaves_no_session_after_a_reset(first: str) -> None:
    email, user_id = await _person()
    pair = await auth.login(email=email, password=_PASSWORD)
    async with _client() as c:

        async def renew() -> Response:
            return await c.post("/auth/refresh", json={"refresh_token": pair.refresh_token})

        async def reset() -> Response:
            return await _reset(c, user_id, _CHANGED)

        order = [renew, reset] if first == "renewal" else [reset, renew]
        async with asyncio.TaskGroup() as group:
            async with _held(_row_of(pair.refresh_token)) as stopped:
                asked = []
                for n, ask in enumerate(order, 1):
                    asked.append(group.create_task(ask()))
                    await stopped(n)
        answers = [task.result() for task in asked]
        renewal = answers[order.index(renew)]
        assert answers[order.index(reset)].status_code == 204
        assert renewal.status_code == (200 if first == "renewal" else 401)
        assert await _alive(c, pair) == (False, False)
        if first == "renewal":
            won = auth.TokenPair(renewal.json()["token"], renewal.json()["refresh_token"])
            assert await _alive(c, won) == (False, False)


@pytest.mark.parametrize("first", ["login", "reset"])
async def test_a_login_with_the_old_password_leaves_no_session_after_a_reset(
    first: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopped where the password was already found right: from there the login
    used to go on to a session the reset had no way to see."""
    email, user_id = await _person()
    checked, go_on = asyncio.Event(), asyncio.Event()
    write = auth._issue_password_login

    async def write_when_told(*args: Any, **kwargs: Any) -> auth.TokenPair:
        checked.set()
        await go_on.wait()
        return await write(*args, **kwargs)

    async with _client() as c:

        async def login() -> Response:
            return await c.post("/auth/login", json={"email": email, "password": _PASSWORD})

        async with asyncio.TaskGroup() as group:
            if first == "login":
                # The password is right and the session not written yet; the
                # reset comes meanwhile, and has to wait for it.
                monkeypatch.setattr(auth, "_issue_password_login", write_when_told)
                entering = group.create_task(login())
                await checked.wait()
                resetting = group.create_task(_reset(c, user_id, _CHANGED))
                await _stopped(1)
                go_on.set()
            else:
                # The reset has the account; the login reads the old password,
                # which is still the one others see, and has to wait for it.
                # The link is made before: writing one waits for the account too.
                link = await _link(user_id, PasswordResetToken)
                async with _held(select(User).where(User.id == user_id)) as stopped:
                    resetting = group.create_task(_reset(c, user_id, _CHANGED, link=link))
                    await stopped(1)
                    entering = group.create_task(login())
                    await stopped(2)
        assert resetting.result().status_code == 204
        entered = entering.result()
        assert entered.status_code == (200 if first == "login" else 401), entered.text
        if first == "login":
            pair = auth.TokenPair(entered.json()["token"], entered.json()["refresh_token"])
            assert await _alive(c, pair) == (False, False)
    async with admin_session() as s:
        left = select(RefreshToken).where(
            RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None)
        )
        assert (await s.scalars(left)).all() == []


@pytest.mark.parametrize("language", ["en", "it"])
async def test_a_changed_password_is_told_to_the_address(language: str) -> None:
    email, user_id = await _person()
    async with admin_session() as s:
        (await s.get_one(User, user_id)).language = language
    sent: list[OutboundEmail] = []

    class Keeps:
        async def send(self, message: OutboundEmail) -> None:
            sent.append(message)

    class Breaks:
        async def send(self, message: OutboundEmail) -> None:
            raise OSError("no mail server")

    async with _client() as c:
        try:
            set_mailer(Keeps())
            assert (await _reset(c, user_id, _CHANGED)).status_code == 204
            set_mailer(Breaks())
            assert (await _reset(c, user_id, _CHANGED_AGAIN)).status_code == 204
        finally:
            set_mailer(LogMailer())
    assert [m.to for m in sent] == [email]
    assert "/settings/connections" in sent[0].body and "/forgot-password" in sent[0].body
    assert ("password" in sent[0].subject) and ("sessioni" in sent[0].body) == (language == "it")
    assert await auth.login(email=email, password=_CHANGED_AGAIN)


async def test_a_setup_beside_the_activation_does_not_replace_its_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The setup, asked while the account was not on yet, waits for the
    activation and is then written after it. On 30c94085 it was let through: the
    second factor was on with a secret that the owner's phone does not have."""
    monkeypatch.setattr(mfa, "_step_now", lambda: 60_000_000)
    email, user_id = await _person()
    bearer = _bearer(await auth.login(email=email, password=_PASSWORD))
    async with _client() as c, asyncio.TaskGroup() as group:
        totp = pyotp.TOTP((await c.post("/mfa/setup", headers=bearer)).json()["secret"])
        code = {"totp_code": totp.generate_otp(60_000_000)}
        async with _held(select(User).where(User.id == user_id)) as stopped:
            activation = group.create_task(c.post("/mfa/activate", json=code, headers=bearer))
            await stopped(1)
            setup = group.create_task(c.post("/mfa/setup", headers=bearer))
            await stopped(2)
        answers = [(await activation).status_code, (await setup).status_code]
        login = {"email": email, "password": _PASSWORD, "totp_code": totp.generate_otp(60_000_001)}
        answers.append((await c.post("/auth/login-mfa", json=login)).status_code)
    assert answers == [200, 409, 200]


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
async def test_a_number_json_cannot_write_is_refused(number: str) -> None:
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
