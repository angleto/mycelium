"""Adversarial verification of task 6568cd4d (person confirmations, stdio
as a model), written by a verifier that did not author the work; ported to
decision requests about an act (task 564847f4, migration 0097,
docs/adr/0122), each claim kept.

Each test states the claim it attacks. A test that fails here is a claim the
delivery makes and the code does not keep; a test that passes is a claim that
held against the attack.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from _fake_embedder import FakeEmbedder  # type: ignore[import-not-found]
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from tests_helpers import live_api, stdio_agent, stdio_params

from mycelium_api.main import app
from mycelium_core.db import tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.services import decision_requests as svc
from mycelium_core.services import person_acts, person_notify
from mycelium_core.services.act_words import Reader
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
    """Claim (ADR-0066 amendment, docs/adr/0122 as amended): "The channel the
    model cannot reach is the person's own session: no MCP tool answers, and
    the decision routes are HUMAN_ONLY."

    The model on stdio holds an agent token. It is given here the most it
    could learn, the digest of the very text the person reads, and presents
    its token to POST /decisions/answer, as the owner it works for (without
    the role the refusal would be the economics one, which says nothing
    about the model)."""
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
        shown = (await c.get(f"/decisions/{prop['decision_id']}", headers=_h(p))).json()
        act = next(o for o in shown["options"] if o["kind"] == "act")
        r = await c.post(
            "/decisions/answer",
            headers={
                "Authorization": f"Bearer {model_token}",
                "X-Workspace-Id": p["workspace_id"],
                "X-Workspace-Role": "owner",
            },
            json={"decision_id": prop["decision_id"], "digest": shown["digest"], "key": act["key"]},
        )
    assert r.status_code == 403, (
        f"a model holding the stdio agent token answered its own proposal: {r.status_code} {r.text}"
    )
    assert r.json()["code"] == "agent.person_only", r.text


# ----- b. what is shown against what runs -----------------------------------


async def _described(operation: str, params: dict[str, Any]) -> dict[str, dict[str, Any]]:
    async with _client() as c:
        p = await _signup(c)
    async with tenant_session(p["workspace_id"], p["user_id"], actor_kind="human_api") as s:
        fields = await person_acts.describe(s, operation, params, Reader("en"))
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

#: The fewest columns a request about an act is inserted with; the database
#: writes the rest (``decision_requests_stamp``, migration 0097).
_INSERT_ACT = (
    "INSERT INTO decision_requests (id, org_id, person_id, subject, context, question, "
    "options, recommended_key, recommendation, admits_other, digest, state, "
    "created_by_kind{extra}) "
    "VALUES (gen_random_uuid(), :o, :u, 'act', 'c', 'q', "
    '\'[{{"key": "k", "kind": "answer", "label": "L", "consequence": "C"}}]\', '
    "'k', 'r', false, 'x', 'open', 'x'{values}) "
)


async def test_the_database_writes_every_proposer_column() -> None:
    """Claim (0077, kept by 0097): "the proposer is the inserting session,
    never a value the caller sends". ``created_by_identity_id``, which the
    page renders as "assistant @handle", must be stamped: otherwise an agent
    session writes any identity of the workspace there, the person's own
    included."""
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
                    _INSERT_ACT.format(extra=", created_by_identity_id", values=", :i")
                    + "RETURNING created_by_kind, created_by_identity_id"
                ),
                {"o": uuid.UUID(p["workspace_id"]), "u": uuid.UUID(p["user_id"]), "i": ident},
            )
        ).one()
    assert row[0] == "mcp_token"
    assert row[1] is None, "created_by_identity_id kept the value the inserting session sent"


async def _proposed_without_session(p: dict[str, Any]) -> uuid.UUID:
    async with _client() as c:
        r = await c.post("/tasks", headers=_h(p), json={"title": "t"})
        await stdio_agent(p["token"], p["workspace_id"])
        prop = await TOOLS["set_task_budget"](
            token=p["token"], org_id=p["workspace_id"], task_id=r.json()["id"], tokens=1
        )
    return uuid.UUID(prop["decision_id"])


def _run_without_session_settings(org: str, did: uuid.UUID, stmts: tuple[str, ...]) -> None:
    """Each statement in a session of the application role carrying only
    ``app.current_org``: refused, or touching no row."""
    from mycelium_core.config import get_settings

    url = get_settings().database_url.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    try:
        for stmt in stmts:
            with engine.begin() as conn:
                # Without app.current_org RLS hides the row: set the org only,
                # as the most a session of the role can claim without a caller.
                conn.execute(text("SELECT set_config('app.current_org', :o, true)"), {"o": org})
                try:
                    res = conn.execute(text(stmt), {"i": did})
                except DBAPIError:
                    continue
                assert res.rowcount == 0, stmt
    finally:
        engine.dispose()


async def test_the_database_alone_holds_without_session_settings() -> None:
    """A session of the application role with no ``app.*`` settings but
    its workspace: no answer, no change to the clock, no delete."""
    async with _client() as c:
        p = await _signup(c)
    did = await _proposed_without_session(p)
    _run_without_session_settings(
        p["workspace_id"],
        did,
        (
            "UPDATE decision_requests SET state = 'answered', answered_via = 'option', "
            "answer_key = options->0->>'key', channel = 'person_session' WHERE id = :i",
            "UPDATE decision_requests SET expires_at = now() + interval '1 year' WHERE id = :i",
            "DELETE FROM decision_requests WHERE id = :i",
        ),
    )


async def test_the_database_alone_keeps_the_arguments_without_session_settings() -> None:
    """The same session, rewriting the arguments of the act: the claim of
    0077 was that no session of the role changes them."""
    async with _client() as c:
        p = await _signup(c)
    did = await _proposed_without_session(p)
    _run_without_session_settings(
        p["workspace_id"],
        did,
        (
            "UPDATE decision_requests SET options = (SELECT jsonb_agg(CASE "
            "WHEN o->>'kind' = 'act' THEN jsonb_set(o, '{params}', '{}'::jsonb) ELSE o END) "
            "FROM jsonb_array_elements(options) o) WHERE id = :i",
        ),
    )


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

    await asyncio.gather(*(one() for _ in range(person_notify.NOTIFY_PER_HOUR * 2)))
    async with tenant_session(p["workspace_id"], p["user_id"], actor_kind="human_api") as s:
        sent = (
            (
                await s.execute(
                    sa.select(Notification.channel).where(
                        Notification.user_id == uuid.UUID(p["user_id"]),
                        Notification.kind == svc.NOTIFICATION_KIND_ACT,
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
    assert max(per.values()) <= person_notify.NOTIFY_PER_HOUR, per


# ----- e. what stdio is told ------------------------------------------------


async def test_the_stdio_instructions_name_only_tools_stdio_lists() -> None:
    """Claim (6d3156ec): "the instructions name no tool that is not one".
    Measured on the real stdio entry point: the tools it lists, and the
    instructions it sends at initialize."""
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    async with _client() as c:
        p = await _signup(c)
    raw = await stdio_agent(p["token"], p["workspace_id"])
    # stdio is a client of a real server since docs/adr/0117.
    async with (
        live_api() as origin,
        stdio_client(stdio_params(raw, origin)) as (read, write),
        ClientSession(read, write) as session,
    ):
        init = await session.initialize()
        listed = {t.name for t in (await session.list_tools()).tools}
    quoted = set(re.findall(r"'([a-z_]+)'", init.instructions or ""))
    # 'search_tools' is quoted by the registry surface as an example of a name
    # a description may carry; it predates this branch and is left aside.
    named_tools = {q for q in quoted if "_" in q or q in {"whoami", "help"}} - {"search_tools"}
    missing = sorted(named_tools - listed)
    assert not missing, f"stdio instructions tell the model to call {missing}, not listed"
