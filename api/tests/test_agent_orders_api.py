"""Machines, orders to start an agent, and stops through the surfaces that
reach them (docs/adr/0121, amendment of 2026-12-22): the routes and the MCP
tools, against the real application.

The rules live in ``services.agent_orders`` and are tested in
core/tests/test_agent_orders.py. What is pinned here is what only a surface
can get wrong: which caller each door takes for a person, which answers carry
the instruction, and that a model's order is a proposal.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from httpx import ASGITransport, AsyncClient
from test_sessions_surfaces import _owner, _token  # type: ignore[import-not-found]

from mycelium_api.main import app
from mycelium_mcp import server as mcp_server
from mycelium_mcp import tools_agents, tools_person_acts

WORDS = "Port the footer 7f3a"
OFFER: dict[str, Any] = {
    "name": "lab",
    "projects": ["website"],
    "seats": 1,
    "services": [
        {
            "key": "claude_code",
            "name": "Claude Code",
            "models": ["large"],
            "modes": ["read_only", "edit"],
            "capabilities": ["resume"],
        }
    ],
}


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _machine(c: AsyncClient) -> tuple[dict[str, str], dict[str, str], str]:
    """The person, the orchestrator's credential, and its machine."""
    owner = await _owner(c)
    host, _ = await _token(c, owner, "cli")
    r = await c.post("/agents/machines/register", headers=host, json=OFFER)
    assert r.status_code == 200, r.text
    return owner, host, r.json()["id"]


def _order(machine: str, **changed: Any) -> dict[str, Any]:
    return {
        "machine_id": machine,
        "project": "website",
        "service": "claude_code",
        "mode": "edit",
        "instruction": WORDS,
        **changed,
    }


async def test_an_order_goes_from_the_page_to_the_machine_and_to_its_session() -> None:
    async with _client() as c:
        owner, host, machine = await _machine(c)
        (seen,) = (await c.get("/agents/machines", headers=owner)).json()["machines"]
        assert (seen["id"], seen["mine"], seen["heard"]) == (machine, True, True)

        r = await c.post("/agents/orders", headers=owner, json=_order(machine))
        assert r.status_code == 200, r.text
        order = r.json()
        assert (order["status"], order["worktree"]) == ("queued", True)
        assert WORDS not in r.text

        poll = {"machine_id": machine, "free_seats": 1}
        got = (await c.post("/agents/machines/poll", headers=host, json=poll)).json()
        assert (got["order"]["id"], got["order"]["instruction"]) == (order["id"], WORDS)
        assert (await c.post("/agents/machines/poll", headers=host, json=poll)).json() == {
            "stops": [],
            "order": None,
        }

        opened = await c.post(
            "/sessions/open",
            headers=host,
            json={
                "agent": "claude_code",
                "host_ref": "started",
                "machine": "lab",
                "reported_by": "orchestrator",
            },
        )
        sid = opened.json()["session"]["id"]
        r = await c.post(
            "/agents/orders/report",
            headers=host,
            json={"order_id": order["id"], "outcome": "started", "session_id": sid},
        )
        assert r.status_code == 200, r.text
        (row,) = (await c.get("/agents/orders", headers=owner)).json()["orders"]
        assert (row["status"], row["session_id"]) == ("started", sid)

        stopped = (
            await c.post("/agents/machines/stop", headers=owner, json={"machine_id": machine})
        ).json()
        assert [(s["session_id"], s["status"]) for s in stopped["sessions"]] == [(sid, "queued")]
        (stop,) = (await c.post("/agents/machines/poll", headers=host, json=poll)).json()["stops"]
        r = await c.post(
            "/sessions/messages/outcome",
            headers=host,
            json={"message_id": stop["message_id"], "delivered": True},
        )
        assert r.status_code == 200, r.text
        (after,) = (await c.get("/agents/stops", headers=owner)).json()["stops"]
        assert (after["session_id"], after["status"]) == (sid, "delivered")


async def test_a_credential_of_the_person_orders_and_reads_nothing_reserved() -> None:
    """The CLI's token and an MCP one: any agent on the machine has them."""
    async with _client() as c:
        owner, host, machine = await _machine(c)
        order = (await c.post("/agents/orders", headers=owner, json=_order(machine))).json()
        agent, _ = await _token(c, owner, "mcp")
        ref = {"machine_id": machine}
        for h in (host, agent):
            for method, path, body in (
                ("POST", "/agents/orders", _order(machine)),
                ("POST", "/agents/orders/withdraw", {"order_id": order["id"]}),
                ("POST", "/agents/machines/stop", ref),
                ("POST", "/agents/machines/forget", ref),
                ("POST", "/agents/stops", {}),
                ("GET", f"/agents/orders/{order['id']}/instruction", None),
            ):
                r = await c.request(method, path, headers=h, json=body)
                assert r.status_code == 403, (path, r.status_code, r.text)
                assert WORDS not in r.text
        r = await c.get(f"/agents/orders/{order['id']}/instruction", headers=owner)
        assert r.json() == {"order_id": order["id"], "instruction": WORDS}


async def test_what_the_machine_does_not_offer_is_refused_by_code() -> None:
    async with _client() as c:
        owner, _, machine = await _machine(c)
        for changed, status, code in (
            ({"project": "payroll"}, 422, "agents.order_project"),
            ({"service": "other"}, 422, "agents.order_service"),
            ({"model": "small"}, 422, "agents.order_model"),
            ({"mode": "never_ask"}, 422, "agents.order_mode"),
            ({"instruction": None}, 422, "agents.order_empty"),
            ({"machine_id": str(uuid.uuid4())}, 404, "agents.machine_not_found"),
        ):
            r = await c.post("/agents/orders", headers=owner, json=_order(machine, **changed))
            assert (r.status_code, r.json()["code"]) == (status, code), r.text
        r = await c.post("/agents/orders", headers=owner, json=_order(machine, mode="anything"))
        assert r.status_code == 422


async def test_a_folder_does_not_reach_the_hub() -> None:
    async with _client() as c:
        host, _ = await _token(c, await _owner(c), "cli")
        for changed in ({"projects": ["/home/ada/site"]}, {"folders": {"site": "/home/ada"}}):
            r = await c.post("/agents/machines/register", headers=host, json={**OFFER, **changed})
            assert r.status_code == 422, r.text


async def test_over_mcp_an_order_is_a_proposal_and_no_answer_carries_the_instruction() -> None:
    async with _client() as c:
        owner, _host, machine = await _machine(c)
        order = (await c.post("/agents/orders", headers=owner, json=_order(machine))).json()
        _, agent = await _token(c, owner, "mcp")
        me = (await c.get("/auth/me", headers=owner)).json()

        principal = mcp_server._PRINCIPAL.set(
            (uuid.UUID(str(me["user_id"])), uuid.UUID(owner["X-Workspace-Id"]), uuid.UUID(agent))
        )
        given = {
            "agent_machines_list": {},
            "agent_orders_list": {},
            "agent_stops_list": {},
            "agent_order_write": _order(machine, instruction=f"{WORDS} again"),
            "agent_order_withdraw": {"order_id": order["id"]},
            "agent_machine_stop": {"machine_id": machine},
            "agent_stop_all": {},
        }
        assert set(given) == set(tools_agents.TOOLS), "a tool with no case here"
        try:
            answers = {
                name: await tools_agents.TOOLS[name](token="", org_id="", **arguments)
                for name, arguments in given.items()
            }
            asked = answers["agent_order_write"]["decision_id"]
            answers["decision_status"] = await tools_person_acts.TOOLS["decision_status"](
                token="", org_id="", decision_id=asked
            )
        finally:
            mcp_server._PRINCIPAL.reset(principal)

        for name, answer in answers.items():
            assert WORDS not in json.dumps(answer, default=str), name
        acts = {n for n in given if not n.endswith("_list")}
        assert {n for n in given if answers[n].get("status") == "pending"} == acts
        # Nothing was done: the one order is the person's own, still queued.
        (row,) = (await c.get("/agents/orders", headers=owner)).json()["orders"]
        assert (row["id"], row["status"]) == (order["id"], "queued")

        shown = (await c.get(f"/decisions/{asked}", headers=owner)).json()
        act = next(o for o in shown["options"] if o["act"])
        r = await c.post(
            "/decisions/answer",
            headers=owner,
            json={
                "decision_id": asked,
                "digest": shown["digest"],
                "key": act["key"],
                "terms": act["act"]["terms"],
            },
        )
        assert r.status_code == 200, r.text
        rows = (await c.get("/agents/orders", headers=owner)).json()["orders"]
        assert len(rows) == 2
        words = f"/agents/orders/{rows[0]['id']}/instruction"
        assert (await c.get(words, headers=owner)).json()["instruction"] == f"{WORDS} again"


async def test_a_stop_carried_out_frees_the_tasks_held_there_and_no_others() -> None:
    async with _client() as c:
        owner, host, machine = await _machine(c)
        agent, _ = await _token(c, owner, "cli")
        held: dict[str, str] = {}
        for name in ("lab", "lab", "laptop"):
            opened = await c.post(
                "/sessions/open",
                headers=host,
                json={
                    "agent": "claude_code",
                    "host_ref": uuid.uuid4().hex,
                    "machine": name,
                    "reported_by": "orchestrator",
                },
            )
            key = opened.json()["join_key"]
            worker = await c.post("/tasks/workers", headers=agent, json={"join_key": key})
            task = await c.post("/tasks", headers=owner, json={"title": name})
            r = await c.post(
                f"/tasks/{task.json()['id']}/leases",
                headers=agent,
                json={"worker_id": worker.json()["id"]},
            )
            assert r.status_code == 200, r.text
            held[task.json()["id"]] = name

        async def leased() -> set[str]:
            return {x["task_id"] for x in (await c.get("/tasks/leases", headers=owner)).json()}

        await c.post("/agents/machines/stop", headers=owner, json={"machine_id": machine})
        assert await leased() == set(held), "freed before anything ended"
        poll = {"machine_id": machine, "free_seats": 1}
        for stop in (await c.post("/agents/machines/poll", headers=host, json=poll)).json()[
            "stops"
        ]:
            r = await c.post(
                "/sessions/messages/outcome",
                headers=host,
                json={"message_id": stop["message_id"], "delivered": True},
            )
            assert r.status_code == 200, r.text
        assert await leased() == {t for t, name in held.items() if name == "laptop"}
