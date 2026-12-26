"""The secret of an email account goes only to the server it was given for
(task 9481e817).

Observed on 9d0e5dbe: any member of the workspace changed the server, a port or
the certificate of an account and the stored secret stayed, so the next sync
sent the owner's password to a server the member had named.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select, text
from test_f5_api import _CERTIFICATE  # type: ignore[import-not-found]
from tests_helpers import stdio_agent

from mycelium_api.main import app
from mycelium_core.crypto import decrypt_secret
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import DomainError
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.services import email as svc
from mycelium_core.services.memberships import add_member
from mycelium_mcp.gateway import execute_tool

_PASSWORD, _NEW = "the-owners-mail-password", "the-mail-password-of-the-new-server"
_SERVER = {
    "imap_host": "imap.example.test",
    "imap_port": 993,
    "smtp_host": "smtp.example.test",
    "smtp_port": 587,
}
_ELSEWHERE = {"imap_host": "imap.elsewhere.test", "smtp_host": "smtp.elsewhere.test"}


@dataclass(frozen=True)
class _Desk:
    """An account of the owner of a workspace, and the owner and another member
    at it."""

    c: AsyncClient
    org: uuid.UUID
    user: uuid.UUID
    token: str
    as_owner: dict[str, str]
    as_member: dict[str, str]
    account: uuid.UUID

    async def row(self) -> dict[str, Any]:
        async with tenant_session(str(self.org), str(self.user)) as s:
            a = await svc.get_account(s, org_id=self.org, account_id=self.account)
            kept = {f: getattr(a, f) for f in (*_SERVER, "server_certificate", "version")}
            return kept | {"secret": decrypt_secret(a.secret_encrypted)}

    async def patch(self, **body: Any) -> Response:
        """A change the other member asks for, on the account as it is unless
        ``expected_version`` says another."""
        if "expected_version" not in body:
            body["expected_version"] = (await self.row())["version"]
        return await self.c.patch(
            f"/email/accounts/{self.account}", headers=self.as_member, json=body
        )

    async def audited(self) -> list[Any]:
        async with tenant_session(str(self.org), str(self.user)) as s:
            rows = await s.execute(
                select(ActivityLog.action, ActivityLog.diff)
                .where(ActivityLog.entity_id == self.account)
                .order_by(ActivityLog.ts)
            )
            return [(action, diff) for action, diff in rows]


@contextlib.asynccontextmanager
async def _desk(**account: Any) -> AsyncIterator[_Desk]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        people = []
        for _ in range(2):
            email = f"{uuid.uuid4().hex[:10]}@example.test"
            r = await c.post("/auth/signup", json={"email": email, "password": "pw-strong-1"})
            assert r.status_code == 200, r.text
            people.append(r.json())
        owner, _ = people
        org, user = uuid.UUID(owner["workspace_id"]), uuid.UUID(owner["user_id"])
        async with tenant_session(str(org), str(user)) as s:
            await add_member(s, org_id=org, actor_id=user, email=email, role="member")
        as_owner, as_member = (
            {"Authorization": f"Bearer {p['token']}", "X-Workspace-Id": str(org)} for p in people
        )
        made = await c.post(
            "/email/accounts",
            headers=as_owner,
            json={
                "provider": "imap_generic",
                "email_address": "me@example.test",
                "secret": _PASSWORD,
                **_SERVER,
                **account,
            },
        )
        assert made.status_code == 200, made.text
        yield _Desk(
            c=c,
            org=org,
            user=user,
            token=owner["token"],
            as_owner=as_owner,
            as_member=as_member,
            account=uuid.UUID(made.json()["id"]),
        )


def _code(r: Response) -> tuple[int, str | None]:
    return r.status_code, r.json().get("code")


@pytest.mark.parametrize(
    ("before", "change"),
    [
        ({}, {"imap_host": "imap.elsewhere.test"}),
        ({}, {"imap_port": 1993}),
        ({}, {"smtp_host": "smtp.elsewhere.test"}),
        ({}, {"smtp_port": 1587}),
        ({}, {"server_certificate": _CERTIFICATE}),
        ({"server_certificate": _CERTIFICATE}, {"server_certificate": None}),
        ({"smtp_host": None}, {"smtp_host": "smtp.elsewhere.test"}),
        ({}, {"smtp_port": None}),
        ({}, {"display_name": "Mail", "imap_host": "imap.elsewhere.test"}),
        ({}, {"imap_host": "imap.elsewhere.test", "secret": None}),
    ],
    ids=[
        "imap_host",
        "imap_port",
        "smtp_host",
        "smtp_port",
        "server_certificate",
        "the certificate removed",
        "the first smtp_host",
        "a port cleared",
        "beside another field",
        "a password said to be none",
    ],
)
async def test_another_server_is_refused_without_the_password(
    before: dict[str, Any], change: dict[str, Any]
) -> None:
    async with _desk(**before) as desk:
        was, said = await desk.row(), await desk.audited()
        r = await desk.patch(**change)
        assert _code(r) == (400, "email.server_needs_password"), r.text
        assert await desk.row() == was
        assert await desk.audited() == said


async def test_the_password_and_its_server_are_stored_in_one_write(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    async with _desk() as desk:
        was = await desk.row()
        stale = await desk.patch(expected_version=was["version"] + 1, **_ELSEWHERE, secret=_NEW)
        assert _code(stale) == (409, "concurrency.stale_version")
        assert await desk.row() == was
        r = await desk.patch(**_ELSEWHERE, secret=_NEW)
        assert r.status_code == 200, r.text
        assert await desk.row() == was | _ELSEWHERE | {
            "secret": _NEW,
            "version": was["version"] + 1,
        }
        audited = await desk.audited()
        assert audited[-1] == ("update", _ELSEWHERE | {"secret": "changed"})
        shown = await desk.c.get(f"/email/accounts/{desk.account}", headers=desk.as_owner)
    for where in (stale.text, r.text, shown.text, str(audited), caplog.text):
        assert _NEW not in where and _PASSWORD not in where


async def test_what_stays_and_what_is_no_server_ask_for_nothing() -> None:
    async with _desk(server_certificate=_CERTIFICATE) as desk:
        was = await desk.row()
        same = await desk.patch(
            **_SERVER,
            # Pasted with a comment, which is not stored.
            server_certificate=f"the bridge's\n{_CERTIFICATE}",
            display_name="Mail",
            status="disabled",
        )
        options = await desk.patch(status="active", ingest_to_memory=True, auto_draft_replies=True)
        assert (same.status_code, options.status_code) == (200, 200), (same.text, options.text)
        await stdio_agent(desk.token, desk.org)
        for tool in ("set_email_ingest_to_memory", "set_email_auto_draft_replies"):
            out = await execute_tool(
                name=tool,
                arguments={
                    "account_id": str(desk.account),
                    "expected_version": (await desk.row())["version"],
                    "enabled": False,
                },
            )
            assert "error" not in out, out
        assert await desk.row() == was | {"version": was["version"] + 4}


async def test_the_service_refuses_it_whoever_calls() -> None:
    async with _desk() as desk:
        was = await desk.row()
        for values, secret in (({"imap_port": 1993}, None), ({"imap_port": 1993}, ""), ({}, "")):
            async with tenant_session(str(desk.org), str(desk.user)) as s:
                with pytest.raises(DomainError) as refused:
                    await svc.update_account(
                        s,
                        org_id=desk.org,
                        actor_id=desk.user,
                        account_id=desk.account,
                        expected_version=was["version"],
                        values=values or {"display_name": "Mail"},
                        secret=secret,
                    )
            assert refused.value.code == "email.server_needs_password"
        assert await desk.row() == was


@pytest.mark.parametrize("secret", [None, _NEW])
async def test_a_google_account_has_no_server_but_googles(secret: str | None) -> None:
    """Its token opens the mailbox by itself: no password makes another server
    one it was given for."""
    async with _desk(provider="gmail") as desk:
        was = await desk.row()
        r = await desk.patch(**_ELSEWHERE, secret=secret)
        assert _code(r) == (400, "email.server_is_google"), r.text
        assert "remove the account" in r.json()["detail"]
        assert await desk.row() == was
        named = await desk.patch(**_SERVER, display_name="Mail")
        assert named.status_code == 200, named.text


async def _somebody_waits() -> None:
    async with asyncio.timeout(60):
        while True:
            async with admin_session() as s:
                if await s.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE wait_event_type = 'Lock' AND datname = current_database()"
                    )
                ):
                    return
            await asyncio.sleep(0.05)


async def test_a_server_changed_meanwhile_is_not_taken_for_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner moves the account to a new server, with its password, while a
    member sends the server it had until then with the version the owner's write
    will have. A member who read the account before that write and wrote after
    it would put the old server back under the new password: without the lock
    this answered 200 and did."""
    write, reached, owner_done = svc.optimistic_update, asyncio.Event(), asyncio.Event()

    async def after_the_owner(*args: Any, **kwargs: Any) -> int:
        reached.set()
        await owner_done.wait()
        return await write(*args, **kwargs)

    async with _desk() as desk:
        was = await desk.row()
        async with tenant_session(str(desk.org), str(desk.user)) as s:
            version = await svc.update_account(
                s,
                org_id=desk.org,
                actor_id=desk.user,
                account_id=desk.account,
                expected_version=was["version"],
                values=dict(_ELSEWHERE),
                secret=_NEW,
            )
            monkeypatch.setattr(svc, "optimistic_update", after_the_owner)
            back = asyncio.create_task(
                desk.patch(expected_version=version, imap_host=_SERVER["imap_host"])
            )
            stops = {asyncio.create_task(w) for w in (_somebody_waits(), reached.wait())}
            _, still = await asyncio.wait(stops, return_when=asyncio.FIRST_COMPLETED)
            for task in still:
                task.cancel()
        owner_done.set()
        r = await back
        assert _code(r) == (400, "email.server_needs_password"), r.text
        assert await desk.row() == was | _ELSEWHERE | {"secret": _NEW, "version": version}


async def test_a_refused_body_is_not_repeated() -> None:
    """A field missing, and a password of the wrong type: the framework's own
    answer repeats what was sent, in the first case the whole body."""
    async with _desk() as desk:
        url = f"/email/accounts/{desk.account}"
        for body in (
            {"imap_port": 1993, "secret": _NEW},
            {"expected_version": 1, "secret": [_NEW]},
        ):
            r = await desk.c.patch(url, headers=desk.as_member, json=body)
            assert r.status_code == 422, r.text
            assert r.json()["detail"][0]["loc"][0] == "body"
            assert _NEW not in r.text, r.text
        signing = await desk.c.post("/auth/login", json={"password": _NEW})
        assert signing.status_code == 422 and _NEW not in signing.text, signing.text
