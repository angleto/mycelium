"""A confirmation is signed with the person's passkey (docs/adr/0112, task
6568cd4d, decision of 2026-12-11 on the task).

Every assertion here is made by ``tests_helpers.SoftwareAuthenticator``: an
ES256 key generated in the test that signs what a platform authenticator
signs, so the server's WebAuthn verification (``fido2``) runs on real
signatures and real client data.

Mutants run on 2026-12-11 against this file and reverted, each failing the
test named:

* ``passkeys.bound`` ignoring the proposal and the page (the nonce alone):
  ``test_an_assertion_for_one_proposal_does_not_confirm_another`` and
  ``test_an_assertion_over_a_page_that_changed_does_not_confirm``;
* the state's ``user_verification`` not required:
  ``test_an_assertion_without_user_verification_is_refused``;
* ``_spend`` not marking the challenge used: ``test_a_challenge_is_used_once``;
* the origin check accepting any origin:
  ``test_an_assertion_from_another_origin_is_refused``;
* the counter check removed: ``test_a_counter_that_does_not_move_is_refused``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from _fake_embedder import FakeEmbedder  # type: ignore[import-not-found]
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text
from tests_helpers import (
    SoftwareAuthenticator,
    as_agent,
    confirm_with_passkey,
    register_passkey,
    stdio_agent,
    stepped_up,
)

from mycelium_api.main import app
from mycelium_core.config import get_settings
from mycelium_core.embedder import set_embedder_override
from mycelium_core.i18n import MessageCode
from mycelium_mcp.tools_person_acts import TOOLS

_PASSWORD = "pw-strong-123"


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


class _Person:
    def __init__(self, c: AsyncClient, su: dict[str, Any], email: str) -> None:
        self.c = c
        self.token: str = su["token"]
        self.org: str = su["workspace_id"]
        self.email = email
        self._model: str | None = None

    def h(self, token: str | None = None) -> dict[str, str]:
        # The acts proposed here set a budget, the owner's to write: the
        # person confirms acting as owner, as the web app does for that act.
        return {
            "Authorization": f"Bearer {token or self.token}",
            "X-Workspace-Id": self.org,
            "X-Workspace-Role": "owner",
        }

    async def propose(self, title: str = "budgeted") -> tuple[str, str, str]:
        """A model on stdio, with an agent token of the person's, proposes a
        budget: (task, confirmation, the digest of its arguments)."""
        r = await self.c.post("/tasks", headers=self.h(), json={"title": title})
        assert r.status_code == 200, r.text
        task_id = r.json()["id"]
        if self._model is None:
            self._model = await stdio_agent(self.token, self.org)
        async with as_agent(self._model):
            prop = await TOOLS["set_task_budget"](token="", org_id="", task_id=task_id, tokens=1000)
        assert prop["status"] == "pending", prop
        cid = prop["confirmation_id"]
        shown = (await self.c.get(f"/confirmations/{cid}", headers=self.h())).json()
        return task_id, cid, shown["params_digest"]

    async def challenge(self, cid: str) -> dict[str, Any]:
        r = await self.c.post(
            "/confirmations/challenge", headers=self.h(), json={"confirmation_id": cid}
        )
        assert r.status_code == 200, r.text
        out: dict[str, Any] = r.json()
        return out

    async def confirm(
        self, cid: str, digest: str, challenge_id: str, assertion: dict[str, Any]
    ) -> Response:
        return await self.c.post(
            "/confirmations/confirm",
            headers=self.h(),
            json={
                "confirmation_id": cid,
                "params_digest": digest,
                "challenge_id": challenge_id,
                "assertion": assertion,
            },
        )

    async def status(self, cid: str) -> str:
        r = await self.c.get(f"/confirmations/{cid}", headers=self.h())
        out: str = r.json()["status"]
        return out


async def _signup(c: AsyncClient) -> _Person:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    r = await c.post(
        "/auth/signup",
        json={"email": email, "password": _PASSWORD, "workspace_name": "PASSKEY"},
    )
    assert r.status_code == 200, r.text
    return _Person(c, r.json(), email)


def _refused(r: Response, code: MessageCode) -> None:
    assert r.status_code == 403, r.text
    assert r.json()["code"] == code, r.text


# ----- without a passkey, or without its assertion -------------------------


async def test_without_a_passkey_the_confirmation_says_where_to_register_one() -> None:
    async with _client() as c:
        p = await _signup(c)
        _task, cid, digest = await p.propose()
        r = await c.post("/confirmations/challenge", headers=p.h(), json={"confirmation_id": cid})
        _refused(r, MessageCode.CONFIRMATION_PASSKEY_NONE)
        assert "Settings, Passkeys" in r.json()["detail"], r.text
        r = await c.post(
            "/confirmations/confirm",
            headers=p.h(),
            json={"confirmation_id": cid, "params_digest": digest},
        )
        _refused(r, MessageCode.CONFIRMATION_PASSKEY_NONE)
        assert await p.status(cid) == "pending"


async def test_a_session_without_the_assertion_does_not_confirm() -> None:
    """The web app's session and the terminal's, holding everything a model
    on the same machine can read, do not confirm without the passkey's
    signature."""
    async with _client() as c:
        p = await _signup(c)
        await register_passkey(c, p.h(), _PASSWORD)
        _task, cid, digest = await p.propose()
        r = await c.post(
            "/auth/login", json={"email": p.email, "password": _PASSWORD, "terminal": True}
        )
        terminal = r.json()["token"]
        for token in (p.token, terminal):
            r = await c.post(
                "/confirmations/confirm",
                headers=p.h(token),
                json={"confirmation_id": cid, "params_digest": digest},
            )
            _refused(r, MessageCode.CONFIRMATION_PASSKEY_MISSING)
        assert await p.status(cid) == "pending"


# ----- the path that works, and the passkeys a person keeps -----------------


async def test_the_person_confirms_with_their_passkey() -> None:
    async with _client() as c:
        p = await _signup(c)
        key = await register_passkey(c, p.h(), _PASSWORD)
        _task, cid, digest = await p.propose()
        r = await confirm_with_passkey(c, p.h(), cid, digest, key)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "confirmed"
        listed = (await c.get("/passkeys", headers=p.h())).json()
        assert [k["name"] for k in listed] == ["test key"]
        assert listed[0]["last_used_at"] is not None


async def test_a_person_keeps_more_than_one_passkey_and_revokes_them() -> None:
    async with _client() as c:
        p = await _signup(c)
        first = await register_passkey(c, p.h(), _PASSWORD)
        # Adding and revoking a passkey are the person's acts: each is
        # approved with a passkey they hold (docs/adr/0112).
        second = await register_passkey(c, p.h(), _PASSWORD, approver=first)
        listed = (await c.get("/passkeys", headers=p.h())).json()
        assert len(listed) == 2
        r = await stepped_up(c, p.h(), second, "DELETE", f"/passkeys/{listed[0]['id']}")
        assert r.status_code == 204, r.text
        _task, cid, digest = await p.propose()
        # The revoked one signs nothing any more; the other does.
        r = await confirm_with_passkey(c, p.h(), cid, digest, first)
        _refused(r, MessageCode.PASSKEY_ASSERTION_REFUSED)
        r = await confirm_with_passkey(c, p.h(), cid, digest, second)
        assert r.status_code == 200, r.text
        r = await stepped_up(c, p.h(), second, "DELETE", f"/passkeys/{listed[1]['id']}")
        assert r.status_code == 204, r.text
        _task, cid, digest = await p.propose("another")
        r = await confirm_with_passkey(c, p.h(), cid, digest, second)
        _refused(r, MessageCode.CONFIRMATION_PASSKEY_NONE)


async def test_registering_a_passkey_asks_for_the_password() -> None:
    """A session read from a disk does not register a key its reader holds:
    the password is asked too."""
    async with _client() as c:
        p = await _signup(c)
        r = await c.post("/passkeys/begin", headers=p.h(), json={"password": "not-it"})
        _refused(r, MessageCode.PASSKEY_PASSWORD)
        assert (await c.get("/passkeys", headers=p.h())).json() == []


async def test_the_relying_party_is_the_configured_origin_not_the_host() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://evil.example") as c:
        p = await _signup(c)
        r = await c.post("/passkeys/begin", headers=p.h(), json={"password": _PASSWORD})
        assert r.status_code == 200, r.text
        expected = get_settings().frontend_base_url.split("//", 1)[1].split(":")[0]
        assert r.json()["options"]["rp"]["id"] == expected
        assert r.json()["options"]["authenticatorSelection"]["userVerification"] == "required"


async def test_an_agent_token_does_not_register_a_passkey() -> None:
    async with _client() as c:
        p = await _signup(c)
        raw = await stdio_agent(p.token, p.org)
        r = await c.post(
            "/passkeys/begin",
            headers={"Authorization": f"Bearer {raw}", "X-Workspace-Id": p.org},
            json={"password": _PASSWORD},
        )
        assert r.status_code == 403, r.text


# ----- what the assertion is bound to ---------------------------------------


async def test_an_assertion_for_one_proposal_does_not_confirm_another() -> None:
    async with _client() as c:
        p = await _signup(c)
        key = await register_passkey(c, p.h(), _PASSWORD)
        _a, first, _d = await p.propose("first")
        _b, second, digest = await p.propose("second")
        issued = await p.challenge(first)
        r = await p.confirm(second, digest, issued["challenge_id"], key.get(issued["options"]))
        _refused(r, MessageCode.PASSKEY_ASSERTION_REFUSED)
        assert await p.status(second) == "pending"


async def test_an_assertion_over_a_page_that_changed_does_not_confirm() -> None:
    """The page named the task by its title; renamed after the person
    signed, the page shows something else, and the signature does not
    confirm it."""
    async with _client() as c:
        p = await _signup(c)
        key = await register_passkey(c, p.h(), _PASSWORD)
        task, cid, digest = await p.propose("as read")
        issued = await p.challenge(cid)
        assertion = key.get(issued["options"])
        version = (await c.get(f"/tasks/{task}", headers=p.h())).json()["version"]
        r = await c.patch(
            f"/tasks/{task}",
            headers=p.h(),
            json={"title": "renamed", "expected_version": version},
        )
        assert r.status_code == 200, r.text
        r = await p.confirm(cid, digest, issued["challenge_id"], assertion)
        _refused(r, MessageCode.PASSKEY_ASSERTION_REFUSED)
        assert await p.status(cid) == "pending"


async def test_an_assertion_without_user_verification_is_refused() -> None:
    async with _client() as c:
        p = await _signup(c)
        key = await register_passkey(c, p.h(), _PASSWORD)
        _task, cid, digest = await p.propose()
        issued = await p.challenge(cid)
        assert issued["options"]["userVerification"] == "required"
        r = await p.confirm(
            cid, digest, issued["challenge_id"], key.get(issued["options"], uv=False)
        )
        _refused(r, MessageCode.PASSKEY_ASSERTION_REFUSED)
        assert await p.status(cid) == "pending"


async def test_a_challenge_is_used_once() -> None:
    """An authenticator that keeps no counter (0 every time, as many synced
    passkeys) is stopped from replaying only by the challenge being spent:
    the first attempt, refused, spends it, and the valid assertion over the
    same challenge is refused after it."""
    async with _client() as c:
        p = await _signup(c)
        key = await register_passkey(c, p.h(), _PASSWORD, SoftwareAuthenticator(step=0))
        _task, cid, digest = await p.propose()
        issued = await p.challenge(cid)
        r = await p.confirm(
            cid, digest, issued["challenge_id"], key.get(issued["options"], uv=False)
        )
        _refused(r, MessageCode.PASSKEY_ASSERTION_REFUSED)
        r = await p.confirm(cid, digest, issued["challenge_id"], key.get(issued["options"]))
        _refused(r, MessageCode.PASSKEY_CHALLENGE_SPENT)
        assert await p.status(cid) == "pending"


async def test_an_expired_challenge_is_refused() -> None:
    async with _client() as c:
        p = await _signup(c)
        key = await register_passkey(c, p.h(), _PASSWORD)
        _task, cid, digest = await p.propose()
        issued = await p.challenge(cid)
        engine = sa.create_engine(get_settings().database_url_sync)
        try:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE passkey_challenges SET expires_at = now() - interval '1 second' "
                        "WHERE id = :i"
                    ),
                    {"i": uuid.UUID(issued["challenge_id"])},
                )
        finally:
            engine.dispose()
        r = await p.confirm(cid, digest, issued["challenge_id"], key.get(issued["options"]))
        _refused(r, MessageCode.PASSKEY_CHALLENGE_SPENT)


async def test_an_assertion_from_another_origin_is_refused() -> None:
    async with _client() as c:
        p = await _signup(c)
        key = await register_passkey(c, p.h(), _PASSWORD)
        _task, cid, digest = await p.propose()
        issued = await p.challenge(cid)
        assertion = key.get(issued["options"], origin="https://evil.example")
        r = await p.confirm(cid, digest, issued["challenge_id"], assertion)
        _refused(r, MessageCode.PASSKEY_ASSERTION_REFUSED)
        assert await p.status(cid) == "pending"


async def test_a_counter_that_does_not_move_is_refused() -> None:
    """An authenticator that counts: an assertion whose counter is not past
    the last one accepted is a copy of the key signing."""
    async with _client() as c:
        p = await _signup(c)
        key = await register_passkey(c, p.h(), _PASSWORD, SoftwareAuthenticator(counter=5, step=1))
        _a, first, digest = await p.propose("first")
        r = await confirm_with_passkey(c, p.h(), first, digest, key)
        assert r.status_code == 200, r.text
        _b, second, digest = await p.propose("second")
        issued = await p.challenge(second)
        r = await p.confirm(
            second, digest, issued["challenge_id"], key.get(issued["options"], counter=6)
        )
        _refused(r, MessageCode.PASSKEY_SIGN_COUNT)
        assert await p.status(second) == "pending"


async def test_another_persons_passkey_does_not_sign() -> None:
    async with _client() as c:
        p = await _signup(c)
        other = await _signup(c)
        await register_passkey(c, p.h(), _PASSWORD)
        theirs = await register_passkey(c, other.h(), _PASSWORD)
        _task, cid, digest = await p.propose()
        issued = await p.challenge(cid)
        r = await p.confirm(cid, digest, issued["challenge_id"], theirs.get(issued["options"]))
        _refused(r, MessageCode.PASSKEY_ASSERTION_REFUSED)
        assert await p.status(cid) == "pending"
