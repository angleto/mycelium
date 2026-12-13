"""The boundary rule's two host operations over HTTP, through the real
application and database (docs/adr/0119 sections 4 and 5):
``POST /sessions/reset-decision``, which a ``Stop`` hook calls, and
``POST /sessions/reset-redeem``, which the launcher calls right before
typing ``/clear``.

Everything a session does is done as it does it: the hooks with the CLI's
token, the agent with its own token and its worker header. The arm is the
one exception, written into the row: the server draws it at random, and the
test needs arm B.

The services are tested against Postgres in core/tests/test_session_resets.py;
what is pinned here is what only the surface can get wrong: the routes, the
bodies they read and answer, and the codes of their refusals.
"""

from __future__ import annotations

import datetime as dt
import uuid

from httpx import AsyncClient
from sqlalchemy import update
from tests_helpers import StepUpTransport

from mycelium_api.main import app
from mycelium_core.db import tenant_session
from mycelium_core.models.agent_session import AgentSession

PROMPT = "0b9f7f0e-6a4d-4c1e-9d55-2f1c3a7e9b10"


async def _owner(c: AsyncClient) -> dict[str, str]:
    su = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "RESETS",
            },
        )
    ).json()
    return {
        "Authorization": f"Bearer {su['token']}",
        "X-Workspace-Id": su["workspace_id"],
        "X-Workspace-Role": "owner",
    }


async def _token(c: AsyncClient, owner: dict[str, str], scope: str) -> dict[str, str]:
    r = await c.post("/agent-tokens", headers=owner, json={"name": scope, "scope": scope})
    assert r.status_code in (200, 201), r.text
    return {"Authorization": f"Bearer {r.json()['raw']}", "X-Workspace-Id": owner["X-Workspace-Id"]}


class _Session:
    """A session in arm B of an authorized project, whose agent holds a task
    and has begun a turn."""

    owner: dict[str, str]
    hooks: dict[str, str]
    agent: dict[str, str]
    sid: str
    task: str


async def _ready(c: AsyncClient) -> _Session:
    s = _Session()
    s.owner = await _owner(c)
    s.hooks = await _token(c, s.owner, "cli")
    s.agent = await _token(c, s.owner, "cli")
    r = await c.post(
        "/sessions/reset-projects/authorize", headers=s.owner, json={"project": "humus"}
    )
    assert r.status_code == 200, r.text
    opened = await c.post(
        "/sessions/open",
        headers=s.hooks,
        json={
            "agent": "claude_code",
            "host_ref": f"cc-{uuid.uuid4().hex[:8]}",
            "project": "humus",
            "machine": "lab",
        },
    )
    assert opened.status_code == 200, opened.text
    s.sid = opened.json()["session"]["id"]
    me = (await c.get("/auth/me", headers=s.owner)).json()
    user = me.get("user_id") or me.get("id") or me["user"]["id"]
    async with tenant_session(s.owner["X-Workspace-Id"], str(user)) as db:
        changed = await db.execute(
            update(AgentSession).where(AgentSession.id == uuid.UUID(s.sid)).values(reset_arm="B")
        )
        assert changed.rowcount == 1  # type: ignore[attr-defined]  # a CursorResult for an UPDATE
    w = await c.post(
        "/tasks/workers",
        headers=s.agent,
        json={"label": "cc", "join_key": opened.json()["join_key"]},
    )
    assert w.status_code == 200, w.text
    s.agent = {**s.agent, "X-Mycelium-Worker": w.json()["id"]}
    t = await c.post("/tasks", headers=s.owner, json={"title": "Fix the sweep"})
    assert t.status_code in (200, 201), t.text
    s.task = t.json()["id"]
    lease = await c.post(
        f"/tasks/{s.task}/leases", headers=s.agent, json={"worker_id": w.json()["id"]}
    )
    assert lease.status_code == 200, lease.text
    report = await c.post(
        "/sessions/report",
        headers=s.hooks,
        json={"session_id": s.sid, "attention": "working", "prompt": "fix it", "turn": PROMPT},
    )
    assert report.status_code == 200, report.text
    return s


async def _decide(c: AsyncClient, s: _Session, **extra: object) -> dict[str, object]:
    r = await c.post(
        "/sessions/reset-decision",
        headers=s.hooks,
        json={"session_id": s.sid, "prompt_id": PROMPT, "head_moved": True, "failed": False}
        | extra,
    )
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _handoff(c: AsyncClient, s: _Session) -> None:
    note = await c.post(f"/tasks/{s.task}/note", headers=s.agent)
    assert note.status_code == 200, note.text
    part = await c.post(
        f"/notes/{note.json()['id']}/parts",
        headers=s.agent,
        json={"body": "Handoff: fixed; next, merge. Question: merge now?"},
    )
    assert part.status_code in (200, 201), part.text


async def test_a_reset_decided_over_http_is_redeemed_once() -> None:
    """The decision asks for the handoff, then answers reset with a token;
    the launcher's redemption with it names the conversation and the turn's
    start the hook sent, once; the same turn asked again carries no token."""
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        s = await _ready(c)
        first = await _decide(c, s)
        assert first["action"] == "write_handoff"
        assert first["order_token"] is None
        await _handoff(c, s)
        began = dt.datetime.now(dt.UTC).replace(microsecond=0) - dt.timedelta(seconds=40)
        decided = await _decide(c, s, turn_started=began.isoformat())
        assert decided["action"] == "reset"
        token = decided["order_token"]
        assert isinstance(token, str) and len(token) >= 32
        again = await _decide(c, s)
        assert (again["action"], again["order_token"]) == ("reset", None)

        body = {"session_id": s.sid, "prompt_id": PROMPT, "token": token}
        redeemed = await c.post("/sessions/reset-redeem", headers=s.hooks, json=body)
        assert redeemed.status_code == 200, redeemed.text
        assert dt.datetime.fromisoformat(redeemed.json()["turn_started"]) == began
        assert redeemed.json()["host_ref"].startswith("cc-")

        twice = await c.post("/sessions/reset-redeem", headers=s.hooks, json=body)
        assert twice.status_code == 422, twice.text
        assert twice.json()["code"] == "session.reset_not_redeemable"


async def test_a_redemption_the_server_did_not_decide_is_refused() -> None:
    """A made-up token, another turn, and the agent's own credential (the
    model's shell can reach the launcher's socket): refused, and the real
    order is still redeemable afterwards."""
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        s = await _ready(c)
        assert (await _decide(c, s))["action"] == "write_handoff"
        await _handoff(c, s)
        token = (await _decide(c, s))["order_token"]
        body = {"session_id": s.sid, "prompt_id": PROMPT, "token": token}

        made_up = await c.post(
            "/sessions/reset-redeem", headers=s.hooks, json=body | {"token": "x" * 43}
        )
        assert made_up.status_code == 422, made_up.text
        other_turn = await c.post(
            "/sessions/reset-redeem", headers=s.hooks, json=body | {"prompt_id": "other"}
        )
        assert other_turn.status_code == 422, other_turn.text
        agent = await c.post("/sessions/reset-redeem", headers=s.agent, json=body)
        assert agent.status_code == 404, agent.text
        person = await c.post("/sessions/reset-redeem", headers=s.owner, json=body)
        assert person.status_code in (403, 404), person.text

        ok = await c.post("/sessions/reset-redeem", headers=s.hooks, json=body)
        assert ok.status_code == 200, ok.text


async def test_a_redemption_after_a_revocation_is_refused() -> None:
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        s = await _ready(c)
        assert (await _decide(c, s))["action"] == "write_handoff"
        await _handoff(c, s)
        token = (await _decide(c, s))["order_token"]
        r = await c.post(
            "/sessions/reset-projects/revoke", headers=s.owner, json={"project": "humus"}
        )
        assert r.status_code == 200, r.text
        refused = await c.post(
            "/sessions/reset-redeem",
            headers=s.hooks,
            json={"session_id": s.sid, "prompt_id": PROMPT, "token": token},
        )
        assert refused.status_code == 422, refused.text
