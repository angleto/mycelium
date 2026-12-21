"""What a surface answers right after a write is what the database recorded
(thirteenth verification of tasks b871a510 and f17b0650).

The triggers of the tables of evidence date and derive columns of the rows
they write (migration 0063): a lease's start, round and station flag at its
birth, its release, an escalation's raising and resolution, a decision's
date and revocation. The code names none of them and reads each back from
the row. Here every surface that returns such a row from the write that
made it (the REST routes and the MCP tools of the leases, the escalations
and the decisions) is compared, field by field, with the same row read
afterwards; and a lease's deadline is the TTL granted counted from the
start it records.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from httpx import ASGITransport, AsyncClient
from test_escalation_surfaces import ASKED  # type: ignore[import-not-found]
from test_verification_record_surfaces import (  # type: ignore[import-not-found]
    _cli_token,
    _task,
    _to,
)
from tests_helpers import as_agent, mcp_handoff, rest_handoff, stdio_agent

from mycelium_api.main import app
from mycelium_core.config import get_settings

TTL = 900


def _granted(ttl: int) -> float:
    s = get_settings()
    return float(max(s.task_lease_min_ttl_seconds, min(ttl, s.task_lease_max_ttl_seconds)))


def _recorded(decision: dict[str, Any]) -> dict[str, Any]:
    """A decision as the database records it. ``of_current_round`` is not
    recorded: it is read about the one task a listing asks after, whether
    the decision was taken in the round that task is in now (task
    774fed68), so a write about several tasks answers it as null."""
    return {k: v for k, v in decision.items() if k != "of_current_round"}


def _at(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value)


async def _signup(c: AsyncClient) -> tuple[dict[str, str], str, str]:
    su = (
        await c.post(
            "/auth/signup",
            json={"email": f"{uuid.uuid4().hex[:10]}@example.test", "password": "pw-strong-123"},
        )
    ).json()
    owner = {
        "Authorization": f"Bearer {su['token']}",
        "X-Workspace-Id": su["workspace_id"],
        "X-Workspace-Role": "owner",
    }
    return owner, su["token"], su["workspace_id"]


async def _states(c: AsyncClient, h: dict[str, str], task_id: str) -> dict[str, str]:
    return {r["name"]: r["id"] for r in (await c.get(f"/tasks/{task_id}/states", headers=h)).json()}


async def _recorded_lease(
    c: AsyncClient, h: dict[str, str], task_id: str, lease_id: str
) -> dict[str, Any]:
    rows = (
        await c.get(f"/tasks/{task_id}/leases", headers=h, params={"include_released": "true"})
    ).json()
    return next(x for x in rows if x["id"] == lease_id)


async def test_rest_answers_a_lease_as_it_is_recorded() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, _raw, _org = await _signup(c)
        agent = await _cli_token(c, owner)
        tid = await _task(c, owner)
        states = await _states(c, owner, tid)
        assert (await _to(c, owner, tid, states["in_progress"])).status_code == 200
        w = (await c.post("/tasks/workers", headers=agent, json={"label": "a"})).json()["id"]

        taken = await c.post(
            f"/tasks/{tid}/leases", headers=agent, json={"worker_id": w, "ttl_seconds": TTL}
        )
        assert taken.status_code == 200, taken.text
        lease = taken.json()
        # The take's own, beside the lease it answers with.
        assert lease.pop("context")["task_id"] == tid
        assert lease == await _recorded_lease(c, owner, tid, lease["id"])
        held = (_at(lease["expires_at"]) - _at(lease["acquired_at"])).total_seconds()
        assert held == _granted(TTL), lease

        renewed = await c.post(
            f"/tasks/{tid}/leases/renew",
            headers=agent,
            json={"worker_id": w, "ttl_seconds": TTL // 3},
        )
        assert renewed.status_code == 200, renewed.text
        lease = renewed.json()
        assert lease == await _recorded_lease(c, owner, tid, lease["id"])
        held = (_at(lease["expires_at"]) - _at(lease["renewed_at"])).total_seconds()
        assert held == _granted(TTL // 3), lease

        await rest_handoff(c, agent, tid, w)
        released = await c.post(
            f"/tasks/{tid}/leases/release", headers=agent, json={"worker_id": w}
        )
        assert released.status_code == 200, released.text
        lease = released.json()
        assert lease["released_at"] is not None
        assert lease == await _recorded_lease(c, owner, tid, lease["id"])

        pulled = await c.post(
            "/tasks/leases/pull",
            headers=agent,
            json={"state_id": states["in_progress"], "worker_id": w, "ttl_seconds": TTL},
        )
        assert pulled.status_code == 200, pulled.text
        lease = pulled.json()["lease"]
        assert lease == await _recorded_lease(c, owner, tid, lease["id"])

        preempted = await c.post(f"/tasks/{tid}/leases/preempt", headers=owner)
        assert preempted.status_code == 200, preempted.text
        lease = preempted.json()
        assert lease["released_at"] is not None
        assert lease == await _recorded_lease(c, owner, tid, lease["id"])


async def test_mcp_answers_a_lease_as_it_is_recorded() -> None:
    from mycelium_mcp.server import (
        task_lease_acquire,
        task_lease_preempt,
        task_lease_release,
        task_lease_renew,
        task_leases_list,
        task_pull,
        worker_open,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, raw_owner, org = await _signup(c)
        agent = await _cli_token(c, owner)
        tid = await _task(c, owner)
        states = await _states(c, owner, tid)
        assert (await _to(c, owner, tid, states["in_progress"])).status_code == 200
    raw = agent["Authorization"].split(" ", 1)[1]
    owners_model = await stdio_agent(raw_owner, org)

    async def recorded(lease_id: str) -> dict[str, Any]:
        async with as_agent(owners_model):
            rows = await task_leases_list(
                token=raw_owner, org_id=org, task_id=tid, include_released=True
            )
        return next(x for x in rows["items"] if x["lease_id"] == lease_id)

    async with as_agent(raw):
        w = (await worker_open(token="", org_id="", model="m", provider="p"))["worker_id"]
        lease = await task_lease_acquire(
            token="", org_id="", task_id=tid, worker_id=w, ttl_seconds=TTL
        )
        assert lease.pop("context")["task_id"] == tid
        assert lease == await recorded(lease["lease_id"])
        held = (_at(lease["expires_at"]) - _at(lease["acquired_at"])).total_seconds()
        assert held == _granted(TTL), lease
        lease = await task_lease_renew(
            token="", org_id="", task_id=tid, worker_id=w, ttl_seconds=TTL // 3
        )
        assert lease == await recorded(lease["lease_id"])
        await mcp_handoff(tid, w)
        lease = await task_lease_release(token="", org_id="", task_id=tid, worker_id=w)
        assert lease["released_at"] is not None
        assert lease == await recorded(lease["lease_id"])
        pulled = await task_pull(
            token="", org_id="", state_id=states["in_progress"], worker_id=w, ttl_seconds=TTL
        )
        assert pulled["lease"] == await recorded(pulled["lease"]["lease_id"])
    lease = await task_lease_preempt(token=raw_owner, org_id=org, task_id=tid)
    assert lease["released_at"] is not None
    assert lease == await recorded(lease["lease_id"])


async def test_an_escalation_and_a_decision_are_answered_as_recorded() -> None:
    from mycelium_mcp import tools_tasks

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, _raw_owner, _org = await _signup(c)
        agent = await _cli_token(c, owner)
        raw = agent["Authorization"].split(" ", 1)[1]

        async def escalations(task_id: str) -> dict[str, dict[str, Any]]:
            got = (
                await c.get("/tasks/escalations", headers=owner, params={"task_id": task_id})
            ).json()
            return {e["id"]: e for e in got["escalations"]}

        async def decisions(task_id: str) -> dict[str, dict[str, Any]]:
            got = (
                await c.get("/tasks/decisions", headers=owner, params={"task_id": task_id})
            ).json()
            return {d["id"]: _recorded(d) for d in got["decisions"]}

        # REST: raised by a model, its request answered by a person (which
        # resolves it, migration 0097); decided, revoked.
        tid = await _task(c, owner)
        r = await c.post(
            "/tasks/escalate",
            headers=agent,
            json={"task_id": tid, "reason": "spec", "request": ASKED},
        )
        assert r.status_code == 200, r.text
        assert r.json() == (await escalations(tid))[r.json()["id"]]
        esc_id, question = r.json()["id"], r.json()["question"]
        r = await c.post(
            "/decisions/answer",
            headers=owner,
            json={
                "decision_id": question["decision_id"],
                "digest": question["digest"],
                "other": "A",
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["answer"]["answered_at"] is not None
        assert r.json() == (await c.get(f"/decisions/{r.json()['id']}", headers=owner)).json()
        resolved = (await escalations(tid))[esc_id]
        assert resolved["resolved_at"] is not None
        assert resolved["question"]["status"] == "answered"
        r = await c.post(
            "/tasks/decisions",
            headers=owner,
            json={"kind": "wontfix", "task_ids": [tid], "reason": "not needed"},
        )
        assert r.status_code == 200, r.text
        assert _recorded(r.json()) == (await decisions(tid))[r.json()["id"]]
        r = await c.post(
            "/tasks/decisions/revoke", headers=owner, json={"decision_id": r.json()["id"]}
        )
        assert r.status_code == 200, r.text
        assert r.json()["revoked_at"] is not None
        assert _recorded(r.json()) == (await decisions(tid))[r.json()["id"]]

        # MCP: the agent's write, read back over REST. Resolving, deciding and
        # revoking are a person's: over MCP they are proposals, and the row is
        # written when the person confirms it over REST, read back above
        # (task 6568cd4d).
        tid = await _task(c, owner)
        async with as_agent(raw):
            raised = await tools_tasks.TOOLS["escalate_task"](
                token="", org_id="", task_id=tid, reason="scope", request=ASKED
            )
        raised = raised.model_dump(mode="json") if hasattr(raised, "model_dump") else raised
        assert raised == (await escalations(tid))[raised["id"]]
