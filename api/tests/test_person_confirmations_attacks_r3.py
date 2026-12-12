"""Third verification of task 6568cd4d (written by a verifier, not the
author), on origin/2.6 at 90415485: a confirmation is signed with the
person's passkey (docs/adr/0112, migration 0086), and stdio is a client of
the server (docs/adr/0117).

Each test states the claim it attacks. Assertions are made with
``tests_helpers.SoftwareAuthenticator``, which signs real WebAuthn
assertions, so the server's ``fido2`` verification runs on real signatures.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from _fake_embedder import FakeEmbedder  # type: ignore[import-not-found]
from httpx import ASGITransport, AsyncClient, Response
from tests_helpers import (
    SoftwareAuthenticator,
    as_agent,
    live_api,
    register_passkey,
    stdio_agent,
    stdio_params,
    stepped_up,
)

from mycelium_api.main import app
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


class _P:
    def __init__(self, c: AsyncClient, su: dict[str, Any], email: str) -> None:
        self.c = c
        self.token: str = su["token"]
        self.org: str = su["workspace_id"]
        self.user_id: str = su["user_id"]
        self.email = email
        self.model: str | None = None

    def h(self, token: str | None = None) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token or self.token}",
            "X-Workspace-Id": self.org,
            "X-Workspace-Role": "owner",
        }

    async def task(self, title: str = "budgeted") -> str:
        r = await self.c.post("/tasks", headers=self.h(), json={"title": title})
        assert r.status_code == 200, r.text
        return str(r.json()["id"])

    async def propose(self, tokens: int = 1000) -> tuple[str, str, str]:
        task_id = await self.task()
        if self.model is None:
            self.model = await stdio_agent(self.token, self.org)
        async with as_agent(self.model):
            prop = await TOOLS["set_task_budget"](
                token="", org_id="", task_id=task_id, tokens=tokens
            )
        assert prop["status"] == "pending", prop
        cid = prop["confirmation_id"]
        shown = (await self.c.get(f"/confirmations/{cid}", headers=self.h())).json()
        return task_id, cid, shown["params_digest"]

    async def challenge(self, cid: str, token: str | None = None) -> Response:
        return await self.c.post(
            "/confirmations/challenge", headers=self.h(token), json={"confirmation_id": cid}
        )

    async def confirm(
        self,
        cid: str,
        digest: str,
        challenge_id: str,
        assertion: dict[str, Any],
        token: str | None = None,
    ) -> Response:
        return await self.c.post(
            "/confirmations/confirm",
            headers=self.h(token),
            json={
                "confirmation_id": cid,
                "params_digest": digest,
                "challenge_id": challenge_id,
                "assertion": assertion,
            },
        )

    async def status(self, cid: str) -> str:
        r = await self.c.get(f"/confirmations/{cid}", headers=self.h())
        return str(r.json()["status"])

    async def budget(self, task_id: str) -> Any:
        r = await self.c.get(f"/tasks/{task_id}", headers=self.h())
        return r.json().get("budget_tokens")


async def _signup(c: AsyncClient) -> _P:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    r = await c.post(
        "/auth/signup",
        json={"email": email, "password": _PASSWORD, "workspace_name": "VERIFY-R3"},
    )
    assert r.status_code == 200, r.text
    return _P(c, r.json(), email)


async def _terminal(p: _P) -> str:
    """What ``mycelium auth unlock`` stores in ~/.config/mycelium/terminal."""
    r = await p.c.post(
        "/auth/login", json={"email": p.email, "password": _PASSWORD, "terminal": True}
    )
    assert r.status_code == 200, r.text
    return str(r.json()["token"])


# ----- the acceptance end to end: the terminal's session -------------------


async def test_a_model_reading_the_unlocked_terminal_does_not_do_the_reserved_act_itself() -> None:
    """Claim (task acceptance: "dal terminale mediato ... un'azione riservata
    a una persona è rifiutata o chiede la conferma della persona"; decision
    7fbf9153: "Le azioni riservate alla persona richiedono uno step-up con
    passkey ... La regola è la stessa su ogni interfaccia ... Il JWT di
    sessione da solo non conferma più un'azione riservata").

    Attack: the model the passkey keeps from confirming its own proposal does
    not propose at all. It reads the terminal's session from disk and does
    the same act, ``tasks.set_budget``, on REST directly, as the person,
    with a passkey registered and no assertion."""
    async with _client() as c:
        p = await _signup(c)
        await register_passkey(c, p.h(), _PASSWORD)
        task_id = await p.task()
        terminal = await _terminal(p)
        r = await c.post(
            "/tasks/budget", headers=p.h(terminal), json={"task_id": task_id, "tokens": 999}
        )
        after = await p.budget(task_id)
    assert r.status_code in (202, 403) or (r.json() or {}).get("status") == "pending", (
        "a model holding the unlocked terminal's session did the person's reserved act "
        f"without a passkey: {r.status_code} {r.text}; budget now {after}"
    )


# ----- replay, binding, relying party, counter -----------------------------


async def test_a_replayed_assertion_confirms_nothing_else() -> None:
    """Claim (ADR-0112): an assertion is single use and bound to its
    proposal. Attack: the model captures the person's assertion for proposal
    A (it reads the page's traffic) and replays it: on A again with the same
    challenge, on A with a fresh challenge, on B with a fresh challenge."""
    async with _client() as c:
        p = await _signup(c)
        key = await register_passkey(c, p.h(), _PASSWORD, SoftwareAuthenticator(step=1))
        _ta, a, da = await p.propose(tokens=10)
        _tb, b, db = await p.propose(tokens=20)
        issued = (await p.challenge(a)).json()
        assertion = key.get(issued["options"])
        r = await p.confirm(a, da, issued["challenge_id"], assertion)
        assert r.status_code == 200, r.text
        # The same again: A is decided, B never had this challenge.
        again = await p.confirm(a, da, issued["challenge_id"], assertion)
        fresh_b = (await p.challenge(b)).json()
        on_b_fresh = await p.confirm(b, db, fresh_b["challenge_id"], assertion)
        on_b_same = await p.confirm(b, db, issued["challenge_id"], assertion)
        status_b = await p.status(b)
    assert again.status_code in (403, 404, 409), again.text
    assert on_b_fresh.status_code == 403, on_b_fresh.text
    assert on_b_same.status_code == 403, on_b_same.text
    assert status_b == "pending"


async def test_an_assertion_over_another_rp_id_is_refused() -> None:
    """Claim (ADR-0112): the RP ID hash is verified. Attack: a correct
    origin in the client data, but the authenticator data names another
    relying party (a key registered on another site signing)."""
    async with _client() as c:
        p = await _signup(c)
        key = await register_passkey(c, p.h(), _PASSWORD)
        _t, cid, digest = await p.propose()
        issued = (await p.challenge(cid)).json()
        options = dict(issued["options"])
        options["rpId"] = "evil.example"
        r = await p.confirm(cid, digest, issued["challenge_id"], key.get(options))
        status = await p.status(cid)
    assert r.status_code == 403, r.text
    assert r.json()["code"] == MessageCode.PASSKEY_ASSERTION_REFUSED, r.text
    assert status == "pending"


async def test_a_registration_challenge_does_not_confirm() -> None:
    """Claim: a challenge serves one purpose. Attack: the nonce of a
    registration challenge (issued to the person's session after the
    password) is signed and sent as a confirmation's challenge."""
    async with _client() as c:
        p = await _signup(c)
        key = await register_passkey(c, p.h(), _PASSWORD)
        _t, cid, digest = await p.propose()
        # A second registration is approved with the passkey held (round 4).
        r = await stepped_up(c, p.h(), key, "POST", "/passkeys/begin", json={"password": _PASSWORD})
        begun = r.json()
        options = {"rpId": begun["options"]["rp"]["id"], "challenge": begun["options"]["challenge"]}
        r = await p.confirm(cid, digest, begun["challenge_id"], key.get(options))
        status = await p.status(cid)
    assert r.status_code == 403, r.text
    assert status == "pending"


async def test_a_counter_that_goes_back_is_refused() -> None:
    """Claim: the counter must move past the last one accepted. Attack: a
    copy of the key signs with a counter below the one last seen."""
    async with _client() as c:
        p = await _signup(c)
        key = await register_passkey(c, p.h(), _PASSWORD, SoftwareAuthenticator(counter=5, step=5))
        _t1, c1, d1 = await p.propose(tokens=1)
        issued = (await p.challenge(c1)).json()
        assert (
            await p.confirm(c1, d1, issued["challenge_id"], key.get(issued["options"]))
        ).status_code == 200
        _t2, c2, d2 = await p.propose(tokens=2)
        issued = (await p.challenge(c2)).json()
        r = await p.confirm(c2, d2, issued["challenge_id"], key.get(issued["options"], counter=3))
        status = await p.status(c2)
    assert r.status_code == 403, r.text
    assert r.json()["code"] == MessageCode.PASSKEY_SIGN_COUNT, r.text
    assert status == "pending"


async def test_an_agent_token_with_the_persons_assertion_does_not_confirm() -> None:
    """Claim: no agent or MCP credential confirms. Attack: the model holds the
    person's real assertion (captured) and sends it with its agent token, the
    one stdio carries, to the challenge and the confirm routes."""
    async with _client() as c:
        p = await _signup(c)
        key = await register_passkey(c, p.h(), _PASSWORD)
        _t, cid, digest = await p.propose()
        assert p.model
        model_challenge = await p.challenge(cid, token=p.model)
        issued = (await p.challenge(cid)).json()
        r = await p.confirm(
            cid, digest, issued["challenge_id"], key.get(issued["options"]), token=p.model
        )
        status = await p.status(cid)
    assert model_challenge.status_code == 403, model_challenge.text
    assert r.status_code == 403, r.text
    assert status == "pending"


async def test_another_member_cannot_confirm_a_proposal_addressed_to_the_person() -> None:
    """Claim: a confirmation is decided only by the person it is addressed
    to. Attack: another member of the workspace, with a passkey of their own,
    asks the challenge of the person's proposal and signs it."""
    async with _client() as c:
        p = await _signup(c)
        await register_passkey(c, p.h(), _PASSWORD)
        _t, cid, digest = await p.propose()
        q = await _signup(c)
        qkey = await register_passkey(c, q.h(), _PASSWORD)
        q.org = p.org  # acts in the person's workspace with its own session
        ch = await q.challenge(cid)
        signed = None
        if ch.status_code == 200:
            body = ch.json()
            signed = await q.confirm(cid, digest, body["challenge_id"], qkey.get(body["options"]))
        status = await p.status(cid)
    assert ch.status_code in (403, 404), ch.text
    assert signed is None or signed.status_code in (403, 404)
    assert status == "pending"


# ----- the stdio bridge ------------------------------------------------------


async def test_the_bridge_reaches_no_confirmation() -> None:
    """Claim (ADR-0117): the bridge goes through the registry's gate, and a
    confirmation is REST only. Attack: through the real bridge the model asks
    for the confirmation's challenge and confirm, under the names the REST
    routes carry and the operation ids."""
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    async with _client() as c:
        p = await _signup(c)
        await register_passkey(c, p.h(), _PASSWORD)
        _t, cid, digest = await p.propose()
    assert p.model
    outcomes: dict[str, str] = {}
    async with (
        live_api() as origin,
        stdio_client(stdio_params(p.model, origin)) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        listed = {t.name for t in (await session.list_tools()).tools}
        for name in (
            "confirm_confirmation",
            "challenge_confirmation",
            "confirmations.confirm",
            "confirmations.challenge",
        ):
            out = await session.call_tool(name, {"confirmation_id": cid, "params_digest": digest})
            outcomes[name] = "error" if out.isError else str(out.content)
    async with _client() as c:
        p.c = c
        status = await p.status(cid)
    assert not listed & set(outcomes), listed & set(outcomes)
    assert all(v == "error" or "confirmed" not in v for v in outcomes.values()), outcomes
    assert status == "pending"


def test_the_bridge_command_reads_a_checkout_whose_env_file_a_model_can_read() -> None:
    """Measurement for the reformulation of e2544a01 (not a claim of the
    author's): the web snippet starts the bridge with ``uv run --directory
    <checkout>``, so the machine of the model holds a checkout; the API's
    settings read ``.env`` from the working directory. This records whether
    the bridge refuses to start from a checkout whose ``.env`` holds a
    database credential, as it refuses one in its environment. Not run
    against a server: the refusal, if any, is at start."""
    import subprocess
    import sys

    repo = Path(__file__).resolve().parents[2]
    src = (repo / "web/src/components/McpConnect.tsx").read_text()
    assert "'--directory', '/path/to/mycelium'" in src
    env_file = repo / ".env"
    assert not env_file.exists(), "this checkout already has a .env; not touching it"
    env_file.write_text(
        "MYCELIUM_DATABASE_URL=postgresql+asyncpg://mycelium_app:s3cret@db:5432/mycelium\n"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "mycelium_mcp.main"],
            cwd=repo,
            env={
                "PATH": os.environ["PATH"],
                "HOME": os.environ["HOME"],
                "MYCELIUM_MCP_AGENT_TOKEN": "mycelium_at_" + "x" * 40,
                "MYCELIUM_MCP_URL": "http://127.0.0.1:9/mcp/registry",
            },
            input=b"",
            capture_output=True,
            timeout=60,
        )
    finally:
        env_file.unlink()
    err = proc.stderr.decode(errors="replace")
    assert "database" in err.lower() and ".env" in err, (
        f"the bridge does not look at the checkout's .env (exit {proc.returncode}): {err[-400:]}"
    )


# ----- migration 0086 with rows ------------------------------------------------


def test_0086_steps_down_and_up_with_passkeys_and_challenges(own_migrated_database: str) -> None:
    """Migration 0086 is the head's: down to 0085 with a passkey and a
    challenge in it, then up again. The two tables go with their rows (a
    downgrade forgets every passkey: no one confirms until they register
    again) and come back empty, with the grants and constraints."""
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(Path(__file__).resolve().parents[2] / "core" / "alembic.ini"))
    engine = sa.create_engine(own_migrated_database, future=True)
    user = uuid.uuid4()
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text("INSERT INTO users (id, email, password_hash) VALUES (:u, :e, 'x')"),
                {"u": user, "e": f"{user.hex[:8]}@example.test"},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO passkeys (id, user_id, credential_id, credential_data, "
                    "sign_count, name) VALUES (gen_random_uuid(), :u, :c, :d, 0, 'k')"
                ),
                {"u": user, "c": os.urandom(16), "d": os.urandom(64)},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO passkey_challenges (id, user_id, purpose, nonce, expires_at) "
                    "VALUES (gen_random_uuid(), :u, 'register', :n, now() + interval '5 min')"
                ),
                {"u": user, "n": os.urandom(32)},
            )
        command.downgrade(cfg, "0085")
        with engine.connect() as conn:
            gone = conn.execute(
                sa.text(
                    "SELECT to_regclass('passkeys') IS NULL "
                    "AND to_regclass('passkey_challenges') IS NULL"
                )
            ).scalar_one()
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            rev = conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            rows = conn.execute(sa.text("SELECT count(*) FROM passkeys")).scalar_one()
            grant = conn.execute(
                sa.text(
                    "SELECT has_table_privilege('mycelium_app', 'passkey_challenges', 'UPDATE')"
                )
            ).scalar_one()
            check = conn.execute(
                sa.text(
                    "SELECT count(*) FROM pg_constraint "
                    "WHERE conname LIKE '%ck_passkey_challenges_confirmation'"
                )
            ).scalar_one()
    finally:
        engine.dispose()
    assert gone
    # Back at the head, whatever migrations came after 0086.
    from alembic.script import ScriptDirectory

    assert rev == ScriptDirectory.from_config(cfg).get_current_head()
    assert rows == 0
    assert grant
    assert check == 1
