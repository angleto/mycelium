"""A refused move says which move it refused and where the task may go
instead, on REST, MCP and the CLI (task 774fed68).

Before this, ``workflow.transition_not_allowed`` arrived as "Transition not
allowed by the workflow" with no parameters, and the web showed it at the
foot of the task's page: the person learned neither which move was refused
nor which were possible. The refusal now carries ``from_state`` and
``to_state`` (name and id) and ``allowed`` (the names of the states one
transition away, in the board's order) with ``allowed_ids``; the refusals of
a close's evidence carry the same move. The message renders them in the
caller's language.

Observed failing against 0ce544fc, the base without the change: all five
tests fail there (no ``params`` on the REST refusal, no ``from_state`` on
the close's refusal nor in the MCP envelope, no ``of_current_round`` on a
decision, and the CLI printing "Transition not allowed by the workflow").
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from test_verification_record_surfaces import (  # type: ignore[import-not-found]
    _Bridge,
    _cli_token,
    _owner,
    _task,
    _to,
)
from tests_helpers import as_agent
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.cmds import worker as worker_cmd
from mycelium_cli.http import CLIError
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.services import agent_tokens as tokens_svc
from mycelium_core.services.auth import signup


async def _closing_workflow(c: AsyncClient, owner: dict[str, str]) -> dict[str, dict[str, Any]]:
    """The org default rewritten so that the test owns every arc it relies
    on: a checking station with three ways out, each closing state asking
    for its own evidence, and a reopen out of ``wontfix``."""
    wf = next(w for w in (await c.get("/workflows", headers=owner)).json() if w["is_default"])
    states = (await c.get(f"/workflows/{wf['id']}/states", headers=owner)).json()
    keep = {"todo", "in_progress", "done"}
    edits = [
        {k: s[k] for k in ("id", "name", "ord", "is_initial", "is_terminal")}
        for s in states
        if s["name"] in keep
    ]
    edits += [
        {"name": "verify", "ord": 10, "checks_work": True},
        {
            "name": "duplicated",
            "ord": 20,
            "is_terminal": True,
            "closes_work": True,
            "close_evidence": "duplicate_of",
        },
        {
            "name": "wontfix",
            "ord": 30,
            "is_terminal": True,
            "closes_work": True,
            "close_evidence": "person_decision",
        },
    ]
    pairs = [
        ("todo", "in_progress"),
        ("in_progress", "verify"),
        ("verify", "done"),
        ("verify", "todo"),
        ("verify", "duplicated"),
        ("verify", "wontfix"),
        ("done", "todo"),
        ("wontfix", "todo"),
        ("duplicated", "todo"),
    ]
    r = await c.patch(
        f"/workflows/{wf['id']}",
        headers=owner,
        json={
            "name": wf["name"],
            "states": edits,
            "transitions": [{"from_state": a, "to_state": b} for a, b in pairs],
        },
    )
    assert r.status_code == 204, r.text
    got = (await c.get(f"/workflows/{wf['id']}/states", headers=owner)).json()
    return {s["name"]: s for s in got}


async def _into_verify(
    c: AsyncClient, h: dict[str, str], states: dict[str, dict[str, Any]], tid: str
) -> None:
    for name in ("in_progress", "verify"):
        r = await _to(c, h, tid, states[name]["id"])
        assert r.status_code == 200, r.text


async def test_rest_names_the_refused_move_and_the_ones_allowed() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)

        r = await _to(c, owner, tid, states["done"]["id"])

        assert r.status_code == 400, r.text
        body = r.json()
        assert body["code"] == "workflow.transition_not_allowed"
        assert body["params"] == {
            "from_state": "todo",
            "from_state_id": states["todo"]["id"],
            "to_state": "done",
            "to_state_id": states["done"]["id"],
            "allowed": ["in_progress"],
            "allowed_ids": [states["in_progress"]["id"]],
        }
        assert "from todo to done" in body["detail"]
        assert "it can go to: in_progress" in body["detail"]

        # The same refusal in the caller's language, with the same names.
        r = await c.post(
            f"/tasks/{tid}/state",
            headers={**owner, "Accept-Language": "it"},
            json={
                "state_id": states["done"]["id"],
                "expected_version": (await c.get(f"/tasks/{tid}", headers=owner)).json()["version"],
            },
        )
        assert r.json()["detail"] == (
            "Il workflow di questo task non ha una mossa da todo a done. "
            "Da todo può andare in: in_progress"
        )


async def test_a_refused_close_names_the_move_too() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)

        r = await _to(c, owner, tid, states["duplicated"]["id"], duplicate_of=tid)

        assert r.status_code == 400, r.text
        body = r.json()
        assert body["code"] == "task.close_evidence_invalid"
        params = body["params"]
        assert params["reason"] == "duplicate_of_itself"
        assert (params["from_state"], params["to_state"]) == ("verify", "duplicated")
        assert (params["from_state_id"], params["to_state_id"]) == (
            states["verify"]["id"],
            states["duplicated"]["id"],
        )
        assert params["allowed"] == ["todo", "done", "duplicated", "wontfix"]
        assert "from verify to duplicated" in body["detail"]


async def test_a_decision_says_whether_it_closes_the_task_in_its_round() -> None:
    """The web offers a decision to close on only when the server would
    take it: a decision of an earlier round closes nothing."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        r = await c.post(
            "/tasks/decisions",
            headers=owner,
            json={"kind": "wontfix", "task_ids": [tid], "reason": "superseded"},
        )
        assert r.status_code == 200, r.text
        decision = r.json()["id"]

        got = (await c.get("/tasks/decisions", headers=owner, params={"task_id": tid})).json()
        assert [(d["id"], d["of_current_round"]) for d in got["decisions"]] == [(decision, True)]

        r = await _to(c, owner, tid, states["wontfix"]["id"], decision_id=decision)
        assert r.status_code == 200, r.text
        r = await _to(c, owner, tid, states["todo"]["id"])
        assert r.status_code == 200, r.text

        got = (await c.get("/tasks/decisions", headers=owner, params={"task_id": tid})).json()
        assert [(d["id"], d["of_current_round"]) for d in got["decisions"]] == [(decision, False)]


async def test_mcp_returns_the_refused_move_in_its_envelope() -> None:
    from mycelium_mcp.gateway import execute_tool

    async with admin_session() as s:
        su = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="MCP REFUSAL",
        )
    assert su.token is not None
    org = str(su.org_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = {
            "Authorization": f"Bearer {su.token}",
            "X-Workspace-Id": org,
            "X-Workspace-Role": "owner",
        }
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        version = (await c.get(f"/tasks/{tid}", headers=owner)).json()["version"]
    async with tenant_session(org, str(su.user_id)) as s:
        raw = (await tokens_svc.mint(s, org_id=su.org_id, actor_id=su.user_id, name="a")).raw

    async with as_agent(raw):
        worker = await execute_tool("worker_open", {"label": "refusal"})
        assert "error" not in worker, worker
        taken = await execute_tool(
            "task_lease_acquire", {"task_id": tid, "worker_id": worker["worker_id"]}
        )
        assert "error" not in taken, taken
        out = await execute_tool(
            "set_task_state",
            {
                "task_id": tid,
                "expected_version": version,
                "state_id": states["done"]["id"],
                "worker_id": worker["worker_id"],
            },
        )

    err = out["error"]
    assert err["code"] == "workflow.transition_not_allowed"
    assert err["params"]["from_state"] == "todo"
    assert err["params"]["to_state"] == "done"
    assert err["params"]["allowed"] == ["in_progress"]
    assert err["params"]["allowed_ids"] == [states["in_progress"]["id"]]


@pytest.fixture
def _runner() -> Iterator[CliRunner]:
    yield CliRunner()


async def test_the_cli_shows_the_refused_move(
    monkeypatch: pytest.MonkeyPatch, _runner: CliRunner
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        await _closing_workflow(c, owner)
        cli = await _cli_token(c, owner)
        tid = await _task(c, owner)
        loop = asyncio.get_running_loop()

        @contextlib.contextmanager
        def _client(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
            with httpx.Client(transport=_Bridge(loop, c), base_url="http://t", headers=cli) as sc:
                yield sc

        monkeypatch.setattr(tasks_cmd, "client", _client)
        monkeypatch.setattr(worker_cmd, "client", _client)
        monkeypatch.delenv(worker_cmd.ENV_VAR, raising=False)

        def run(app: Any, *args: str) -> Any:
            return _runner.invoke(app, list(args), catch_exceptions=False)

        opened = await asyncio.to_thread(run, worker_cmd.app, "open")
        assert opened.exit_code == 0, opened.output
        worker = opened.stdout.strip().split("=", 1)[1].strip("'\"")

        with pytest.raises(CLIError) as refused:
            await asyncio.to_thread(run, tasks_cmd.app, "to", tid, "done", "--worker", worker)

    # What the CLI prints for an error is the message of this exception.
    shown = str(refused.value)
    assert shown.startswith("400 workflow.transition_not_allowed:"), shown
    assert "from todo to done" in shown, shown
    assert "it can go to: in_progress" in shown, shown
