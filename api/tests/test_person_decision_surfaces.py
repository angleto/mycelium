"""A person's decision about tasks, and the list of tasks waiting for a
person, on the REST routes and the MCP tools against the real app
(docs/adr/0102, docs/adr/0104).

The rules live in ``services.person_decisions`` and
``services.escalations``; asserted here is that each door carries them and
that recording a decision is refused to an agent credential.
"""

from __future__ import annotations

import uuid

from httpx import ASGITransport, AsyncClient
from test_verification_record_surfaces import (  # type: ignore[import-not-found]
    _cli_token,
    _owner,
    _task,
)
from tests_helpers import as_agent

from mycelium_api.main import app
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.services import agent_tokens as tokens_svc
from mycelium_core.services.auth import signup
from mycelium_mcp import tools_person_acts


async def test_rest_records_a_person_s_decision_and_refuses_an_agent_s() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        cli = await _cli_token(c, owner)
        a, b, other = await _task(c, owner), await _task(c, owner), await _task(c, owner)
        body = {"kind": "wontfix", "task_ids": [a, b], "reason": "superseded"}
        r = await c.post("/tasks/decisions", headers=cli, json=body)
        assert r.status_code == 403, r.text
        r = await c.post("/tasks/decisions", headers=owner, json={**body, "reason": "  "})
        assert r.status_code == 400, r.text
        r = await c.post("/tasks/decisions", headers=owner, json=body)
        assert r.status_code == 200, r.text
        decision = r.json()
        assert sorted(decision["task_ids"]) == sorted([a, b])
        assert decision["reason"] == "superseded"
        for tid, n in ((a, 1), (b, 1), (other, 0)):
            got = (await c.get("/tasks/decisions", headers=cli, params={"task_id": tid})).json()
            assert [d["id"] for d in got["decisions"]] == [decision["id"]] * n
        waiting = (await c.get("/tasks/waiting-for-person", headers=cli)).json()
        assert waiting == {"tasks": [], "total": 0, "next_cursor": None, "truncated": False}


async def test_mcp_reads_decisions_and_does_not_record_one() -> None:
    from mycelium_mcp import tools_tasks

    async with admin_session() as s:
        su = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="MCP DECISION",
        )
    assert su.token is not None
    org = str(su.org_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = {
            "Authorization": f"Bearer {su.token}",
            "X-Workspace-Id": org,
            "X-Workspace-Role": "owner",
        }
        tid = await _task(c, owner)
        r = await c.post(
            "/tasks/decisions",
            headers=owner,
            json={"kind": "wontfix", "task_ids": [tid], "reason": "not needed"},
        )
        assert r.status_code == 200, r.text
    async with tenant_session(org, str(su.user_id)) as s:
        raw = (await tokens_svc.mint(s, org_id=su.org_id, actor_id=su.user_id, name="a")).raw

    tools = tools_tasks.TOOLS
    async with as_agent(raw):
        # Deciding is a person's act: the tool proposes it, and nothing is
        # decided until the person confirms (task 6568cd4d).
        proposed = await tools_person_acts.TOOLS["task_decide"](
            token="", org_id="", kind="wontfix", task_ids=[tid], reason="an agent's own"
        )
        assert proposed["status"] == "pending", proposed
        got = await tools["task_decisions"](token="", org_id="", task_id=tid)
        assert [d["reason"] for d in got["decisions"]] == ["not needed"]
        waiting = await tools["tasks_waiting_for_person"](token="", org_id="")
        assert waiting == {"tasks": [], "total": 0, "next_cursor": None, "truncated": False}
