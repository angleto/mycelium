"""Attacks on deciding and closing in one act as proposed over MCP since the
port to 2.6 (task 774fed68): the act a person confirms runs whole or not at
all, whoever proposed it and whatever changed in between."""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_person_confirmations import (  # type: ignore[import-not-found]
    _answer,
    _as_superuser,
    _confirm,
    _embedder,
    _model,
    _option,
    _Person,
    _show,
    _signup,
    _task,
)
from tests_helpers import as_agent

from mycelium_api.main import app
from mycelium_core.db import tenant_session
from mycelium_mcp import gateway, server

__all__ = ["_embedder"]


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _workflow(p: _Person) -> dict[str, str]:
    owner = p.h(role="owner")
    r = await p.c.post(
        "/workflows",
        headers=owner,
        json={
            "name": "decided",
            "states": [
                {"name": "open", "ord": 0, "is_initial": True},
                {
                    "name": "dropped",
                    "ord": 1,
                    "is_terminal": True,
                    "close_evidence": "person_decision",
                },
                {"name": "parked", "ord": 2},
            ],
            "transitions": [
                {"from_state": "open", "to_state": "dropped"},
                {"from_state": "open", "to_state": "parked"},
                {"from_state": "parked", "to_state": "dropped"},
            ],
        },
    )
    assert r.status_code == 200, r.text
    wf = r.json()["id"]
    r = await p.c.post(f"/workflows/{wf}/default", headers=owner)
    assert r.status_code in (200, 204), r.text
    states = (await p.c.get(f"/workflows/{wf}/states", headers=p.h())).json()
    return {s["name"]: s["id"] for s in states}


def _close(task: dict[str, Any], state: str) -> dict[str, Any]:
    return {"task_id": task["id"], "expected_version": task["version"], "state_id": state}


async def _propose(p: _Person, closes: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = await _model(
        p, "task_decide_and_close", p.org, kind="wontfix", closes=closes, reason="superseded"
    )
    assert out["status"] == "pending", out
    return out


async def _rows(p: _Person) -> int:
    async with tenant_session(p.org, str(p.user_id)) as s:
        return int((await s.execute(text("SELECT count(*) FROM person_decisions"))).scalar_one())


async def _at(p: _Person, task: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = (await p.c.get(f"/tasks/{task['id']}", headers=p.h())).json()
    return out


async def test_a_refused_second_close_leaves_nothing_and_the_request_open() -> None:
    """The second close names a state that is no close: the first is undone,
    no decision stays, and the person can still decline."""
    async with _client() as c:
        p = await _signup(c)
        ids = await _workflow(p)
        one, two = await _task(p), await _task(p)
        prop = await _propose(p, [_close(one, ids["dropped"]), _close(two, ids["parked"])])
        r = await _confirm(p, prop["decision_id"])
        assert 400 <= r.status_code < 500, r.text
        body = r.json()
        assert body["code"] == "task.close_evidence_invalid", body
        assert body["params"]["reason"] == "not_a_close", body
        assert body["params"]["task_id"] == two["id"], body
        assert (body["params"]["from_state"], body["params"]["to_state"]) == ("open", "parked")
        assert await _rows(p) == 0
        for t in (one, two):
            now = await _at(p, t)
            assert (now["state_id"], now["version"]) == (ids["open"], t["version"]), now
        shown = (await _show(p, prop["decision_id"])).json()
        assert shown["status"] == "open", shown
        r = await _answer(p, prop["decision_id"], shown["digest"], _option(shown, "answer")["key"])
        assert r.status_code == 200, r.text
        assert await _rows(p) == 0


async def test_an_arc_removed_since_refuses_the_close_and_the_decision() -> None:
    """The arc is no target of the act, so the confirmation runs and the move
    is what refuses: with its names, and with nothing left behind."""
    async with _client() as c:
        p = await _signup(c)
        ids = await _workflow(p)
        task = await _task(p)
        prop = await _propose(p, [_close(task, ids["dropped"])])
        _as_superuser(
            "DELETE FROM workflow_transitions WHERE to_state_id = CAST(:s AS uuid)",
            {"s": ids["dropped"]},
        )
        r = await _confirm(p, prop["decision_id"])
        body = r.json()
        assert body["code"] == "workflow.transition_not_allowed", body
        assert body["params"]["allowed"] == ["parked"], body
        assert await _rows(p) == 0
        assert (await _at(p, task))["state_id"] == ids["open"]


async def test_the_model_that_proposed_still_holding_the_task_does_not_stop_the_person() -> None:
    """The usual proposer holds the task while it proposes."""
    async with _client() as c:
        p = await _signup(c)
        ids = await _workflow(p)
        task = await _task(p)
        async with as_agent(await p.model_token(p.org)):
            w = (await server.worker_open(token="", org_id="", model="m", provider="p"))[
                "worker_id"
            ]
        r = await c.post(
            "/tasks/contract",
            headers=p.h(),
            json={
                "task_id": task["id"],
                "assertions": [{"number": 1, "kind": "judgment", "statement": "It holds."}],
            },
        )
        async with as_agent(await p.model_token(p.org)):
            held = await server.task_lease_acquire(
                token="", org_id="", task_id=task["id"], worker_id=w
            )
        if "error" in held:
            pytest.fail(f"setup: {held} / {r.status_code} {r.text[:300]}")
        task = await _at(p, task)
        prop = await _propose(p, [_close(task, ids["dropped"])])
        r = await _confirm(p, prop["decision_id"])
        assert r.status_code == 200, r.text
        assert (await _at(p, task))["state_id"] == ids["dropped"]
        assert await _rows(p) == 1


@pytest.mark.parametrize("good", [True, False])
async def test_an_escalation_answered_with_the_act_closes_both_or_neither(good: bool) -> None:
    async with _client() as c:
        p = await _signup(c)
        ids = await _workflow(p)
        task = await _task(p)
        r = await c.post(
            "/tasks/escalate",
            headers=p.h(),
            json={
                "task_id": task["id"],
                "reason": "scope",
                "request": {
                    "context": "It overlaps another one.",
                    "question": "Drop it?",
                    "options": [
                        {
                            "label": "Drop it",
                            "consequence": "It is closed.",
                            "act": {
                                "operation": "tasks.decide_and_close",
                                "params": {
                                    "kind": "wontfix",
                                    "closes": [_close(task, ids["dropped" if good else "parked"])],
                                    "reason": "superseded",
                                },
                            },
                        },
                        {"label": "Keep it", "consequence": "Nothing changes."},
                    ],
                    "recommended": "Drop it",
                    "recommendation": "Less work.",
                },
            },
        )
        assert r.status_code == 200, r.text
        lst = (await c.get("/decisions", headers=p.h())).json()
        rows = lst.get("decisions") or lst.get("items") or lst
        did = rows[0].get("decision_id") or rows[0]["id"]
        r = await _confirm(p, did)
        state = (
            await c.get("/tasks/escalations", headers=p.h(), params={"task_id": task["id"]})
        ).json()
        if good:
            assert r.status_code == 200, r.text
            assert (await _at(p, task))["state_id"] == ids["dropped"]
            assert await _rows(p) == 1
            assert state["waiting"] is False, state
        else:
            assert 400 <= r.status_code < 500, r.text
            assert (await _at(p, task))["state_id"] == ids["open"]
            assert await _rows(p) == 0
            assert state["waiting"] is True, state


async def test_ids_as_this_surface_hands_them_out() -> None:
    """MCP shows a task by its first eight digits; the act proposed through
    the gateway with one is proposed about that task or refused, never
    pending about nothing."""
    async with _client() as c:
        p = await _signup(c)
        ids = await _workflow(p)
        task = await _task(p)
        short = {**_close(task, ids["dropped"]), "task_id": task["id"][:8]}
        async with as_agent(await p.model_token(p.org)):
            out = await gateway.execute_tool(
                "task_decide_and_close",
                {"kind": "wontfix", "closes": [short], "reason": "superseded"},
            )
        assert "error" in out or out["status"] == "pending", out
        assert await _rows(p) == 0
