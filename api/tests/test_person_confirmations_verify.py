"""Adversarial verification of task 6568cd4d (person confirmations, stdio
as a model), written by a verifier that did not author the work.

Each test states the claim it attacks. A test that fails here is a claim the
delivery makes and the code does not keep; a test that passes is a claim that
held against the attack.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from _fake_embedder import FakeEmbedder  # type: ignore[import-not-found]
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from tests_helpers import stdio_agent

from mycelium_api.main import app
from mycelium_core.db import tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.models.person_confirmation import PersonConfirmation
from mycelium_core.services import person_confirmations as svc
from mycelium_mcp.tools_person_acts import TOOLS


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _signup(c: AsyncClient) -> dict[str, Any]:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    r = await c.post(
        "/auth/signup",
        json={"email": email, "password": "pw-strong-123", "workspace_name": "VERIFY"},
    )
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


def _h(p: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {p['token']}", "X-Workspace-Id": p["workspace_id"]}


# ----- a. a model confirms its own proposal ---------------------------------


async def test_a_model_on_stdio_does_not_confirm_its_own_proposal() -> None:
    """Claim (ADR-0066 amendment): "The channel the model cannot reach is the
    person's web session: no MCP tool confirms, and the confirmation routes
    are HUMAN_ONLY."

    On stdio the person's session token is an argument the model passes on
    every call: the model holds it. The digest is sha256 of the arguments the
    model itself sent, so it needs nothing from the page. A script the model
    runs (curl, httpx) presents that token to POST /confirmations/confirm,
    which classifies it ``human_api`` with no subject: a person."""
    async with _client() as c:
        p = await _signup(c)
        r = await c.post("/tasks", headers=_h(p), json={"title": "budgeted"})
        task_id = r.json()["id"]
        # The model, over stdio, with the token it was configured with: since
        # 2026-12-09 an agent token, read from the process's environment.
        model_token = await stdio_agent(p["token"], p["workspace_id"])
        prop = await TOOLS["set_task_budget"](
            token=p["token"], org_id=p["workspace_id"], task_id=task_id, tokens=999
        )
        assert prop["status"] == "pending"
        # The model computes the digest of what it sent; it reads no page.
        own_digest = svc.digest(
            {"task_id": task_id, "tokens": 999, "credits": None, "seconds": None}
        )
        # The same model, from a shell, with the same token, as the owner it
        # works for (without the role the refusal would be the economics
        # one, which says nothing about the model).
        r = await c.post(
            "/confirmations/confirm",
            headers={
                "Authorization": f"Bearer {model_token}",
                "X-Workspace-Id": p["workspace_id"],
                "X-Workspace-Role": "owner",
            },
            json={"confirmation_id": prop["confirmation_id"], "params_digest": own_digest},
        )
    assert r.status_code == 403, (
        "a model holding the stdio session token confirmed its own proposal: "
        f"{r.status_code} {r.text}"
    )
    assert r.json()["code"] == "agent.person_only", r.text


# ----- b. what is shown against what runs -----------------------------------


async def _described(operation: str, params: dict[str, Any]) -> dict[str, dict[str, Any]]:
    async with _client() as c:
        p = await _signup(c)
    row = PersonConfirmation(
        org_id=uuid.UUID(p["workspace_id"]),
        person_id=uuid.UUID(p["user_id"]),
        operation=operation,
        params=params,
        params_digest=svc.digest(params),
        targets=[],
        proposed_by_kind="human_stdio",
    )
    async with tenant_session(p["workspace_id"], p["user_id"], actor_kind="human_api") as s:
        fields = await svc.describe(s, row)
    return {f.name: {"value": f.value, "objects": f.objects} for f in fields}


async def test_every_argument_the_act_runs_with_is_shown() -> None:
    """Claim: the page shows the arguments in words, and the confirmation is
    of the arguments shown. ``describe`` drops a field whose value is False,
    so ``update_time_entry(memo=..., billable=False)`` shows the memo and
    runs the billable change unseen."""
    entry = str(uuid.uuid4())
    params = {
        "entry_id": entry,
        "expected_version": 1,
        "memo": "typo",
        "billable": False,
        "task_id": None,
        "note_id": None,
        "clear_note_id": False,
        "started_at": None,
        "ended_at": None,
    }
    shown = await _described("time.entry.update", params)
    assert "billable" in shown, sorted(shown)


@pytest.mark.parametrize(
    ("operation", "params", "field"),
    [
        (
            "workflows.set_project",
            {"project_tag_id": "P", "expected_version": 1, "workflow_id": "W"},
            "workflow_id",
        ),
        (
            "garden.references.choose",
            {"reference_id": "R", "target_kind": "task", "target_id": "W"},
            "target_id",
        ),
        (
            "time.entry.update",
            {
                "entry_id": "R",
                "expected_version": 1,
                "memo": None,
                "billable": None,
                "task_id": "W",
                "note_id": None,
                "clear_note_id": False,
                "started_at": None,
                "ended_at": None,
            },
            "task_id",
        ),
    ],
)
async def test_every_object_an_act_names_is_shown_by_its_title(
    operation: str, params: dict[str, Any], field: str
) -> None:
    """Claim: "Mostra gli argomenti in parole, gli oggetti per titolo".
    An id argument that is not a declared target is rendered as the bare
    uuid, with no title, and its state is not compared at confirmation."""
    filled = {k: (str(uuid.uuid4()) if v in ("P", "R", "W") else v) for k, v in params.items()}
    shown = await _described(operation, filled)
    assert shown[field]["objects"], f"{operation}.{field} shown as {shown[field]['value']!r}"


# ----- d. the database ------------------------------------------------------


async def test_the_database_writes_every_proposer_column() -> None:
    """Claim (0077): "the proposer is the inserting session, never a value
    the caller sends". ``proposed_by_identity_id``, which the page renders
    as "assistant @handle", is not stamped: an agent session writes any
    identity of the workspace there, the person's own included."""
    async with _client() as c:
        p = await _signup(c)
        r = await c.post(
            "/agent-tokens",
            headers={**_h(p), "X-Workspace-Role": "owner"},
            json={"name": "cli", "scope": "cli"},
        )
        token_id = r.json()["id"]
    async with tenant_session(
        p["workspace_id"], p["user_id"], actor_kind="mcp_token", actor_subject_id=token_id
    ) as s:
        ident = (
            await s.execute(
                text("SELECT id FROM identities WHERE user_id = :u LIMIT 1"),
                {"u": uuid.UUID(p["user_id"])},
            )
        ).scalar_one()
        row = (
            await s.execute(
                text(
                    "INSERT INTO person_confirmations (id, org_id, person_id, operation, params, "
                    "params_digest, targets, proposed_by_kind, proposed_by_identity_id, "
                    "expires_at) VALUES (gen_random_uuid(), :o, :u, 'tasks.set_budget', '{}', "
                    "'x', '[]', 'x', :i, now()) RETURNING proposed_by_kind, "
                    "proposed_by_identity_id"
                ),
                {"o": uuid.UUID(p["workspace_id"]), "u": uuid.UUID(p["user_id"]), "i": ident},
            )
        ).one()
    assert row[0] == "mcp_token"
    assert row[1] is None, "proposed_by_identity_id kept the value the inserting session sent"


async def test_the_database_alone_holds_without_session_settings() -> None:
    """A session of the application role with no ``app.*`` settings at all:
    no decision, no change to the arguments, no delete."""
    async with _client() as c:
        p = await _signup(c)
        r = await c.post("/tasks", headers=_h(p), json={"title": "t"})
        await stdio_agent(p["token"], p["workspace_id"])
        prop = await TOOLS["set_task_budget"](
            token=p["token"], org_id=p["workspace_id"], task_id=r.json()["id"], tokens=1
        )
    cid = uuid.UUID(prop["confirmation_id"])
    from mycelium_core.config import get_settings

    url = get_settings().database_url.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    try:
        for stmt in (
            "UPDATE person_confirmations SET outcome = 'confirmed' WHERE id = :i",
            "UPDATE person_confirmations SET params = '{}' WHERE id = :i",
            "UPDATE person_confirmations SET expires_at = now() + interval '1 year' WHERE id = :i",
            "DELETE FROM person_confirmations WHERE id = :i",
        ):
            with engine.begin() as conn:
                # Without app.current_org RLS hides the row: set the org only,
                # as the most a session of the role can claim without a caller.
                conn.execute(
                    text("SELECT set_config('app.current_org', :o, true)"),
                    {"o": p["workspace_id"]},
                )
                try:
                    res = conn.execute(text(stmt), {"i": cid})
                except DBAPIError:
                    continue
                assert res.rowcount == 0, stmt
    finally:
        engine.dispose()


# ----- f. notifications -----------------------------------------------------


async def test_the_cap_holds_when_proposals_arrive_together() -> None:
    """Claim: at most ``NOTIFY_PER_HOUR`` notifications per hour per channel.
    The cap counts committed rows, then inserts: proposals made at the same
    time each see fewer than the cap."""
    from mycelium_core.models.notification import Notification

    async with _client() as c:
        p = await _signup(c)
        r = await c.post("/tasks", headers=_h(p), json={"title": "t"})
        task_id = r.json()["id"]
    await stdio_agent(p["token"], p["workspace_id"])

    async def one() -> Any:
        return await TOOLS["set_task_budget"](
            token=p["token"], org_id=p["workspace_id"], task_id=task_id, tokens=1
        )

    await asyncio.gather(*(one() for _ in range(svc.NOTIFY_PER_HOUR * 2)))
    async with tenant_session(p["workspace_id"], p["user_id"], actor_kind="human_api") as s:
        sent = (
            (
                await s.execute(
                    sa.select(Notification.channel).where(
                        Notification.user_id == uuid.UUID(p["user_id"]),
                        Notification.kind == svc.NOTIFICATION_KIND,
                    )
                )
            )
            .scalars()
            .all()
        )
    per: dict[Any, int] = {}
    for ch in sent:
        per[ch] = per.get(ch, 0) + 1
    assert per, "no notification at all"
    assert max(per.values()) <= svc.NOTIFY_PER_HOUR, per


# ----- e. what stdio is told ------------------------------------------------


async def test_the_stdio_instructions_name_only_tools_stdio_lists() -> None:
    """Claim (6d3156ec): "the instructions name no tool that is not one".
    Measured on the real stdio entry point: the tools it lists, and the
    instructions it sends at initialize."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from mycelium_mcp.main import TOKEN_ENV

    async with _client() as c:
        p = await _signup(c)
    raw = await stdio_agent(p["token"], p["workspace_id"])
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mycelium_mcp.main"],
        env={**os.environ, TOKEN_ENV: raw},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        listed = {t.name for t in (await session.list_tools()).tools}
    quoted = set(re.findall(r"'([a-z_]+)'", init.instructions or ""))
    # 'search_tools' is quoted by the registry surface as an example of a name
    # a description may carry; it predates this branch and is left aside.
    named_tools = {q for q in quoted if "_" in q or q in {"whoami", "help"}} - {"search_tools"}
    missing = sorted(named_tools - listed)
    assert not missing, f"stdio instructions tell the model to call {missing}, not listed"
