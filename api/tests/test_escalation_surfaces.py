"""A task returned to a person, on every surface (docs/adr/0104): the REST
routes, the MCP tools and the CLI's commands, against the real app.

The rules live in ``services.escalations``; what is asserted here is that
each door carries what they need (the proposal on the send-back, the
person's resolution, the budget, the threshold) and refuses what is a
person's to an agent credential.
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
    _call,
    _cli_token,
    _into_station,
    _owner,
    _station_workflow,
    _task,
    _to,
)
from tests_helpers import as_agent
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.cmds import worker as worker_cmd
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.services import agent_tokens as tokens_svc
from mycelium_core.services.auth import signup
from mycelium_mcp import tools_person_acts


async def _default_workflow(c: AsyncClient, owner: dict[str, str]) -> dict[str, Any]:
    wf: dict[str, Any] = next(
        w for w in (await c.get("/workflows", headers=owner)).json() if w["is_default"]
    )
    return wf


async def test_rest_escalates_and_a_person_resolves() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _station_workflow(c, owner)
        cli = await _cli_token(c, owner)
        wf = await _default_workflow(c, owner)
        assert wf["escalate_after_failures"] == 3
        body = {"workflow_id": wf["id"], "failures": 1}
        r = await c.post("/tasks/escalation-threshold", headers=cli, json=body)
        assert r.status_code == 403, r.text
        r = await c.post("/tasks/escalation-threshold", headers=owner, json=body)
        assert r.status_code == 200, r.text
        assert (await _default_workflow(c, owner))["escalate_after_failures"] == 1

        worker = (await c.post("/tasks/workers", headers=cli, json={"label": "c"})).json()["id"]
        tid = await _task(c, owner)
        await _into_station(c, owner, states, tid)
        assert (
            await c.post(f"/tasks/{tid}/leases", headers=cli, json={"worker_id": worker})
        ).is_success
        report: dict[str, Any] = {"cause": "implementation"}
        r = await _to(c, cli, tid, states["todo"]["id"], worker_id=worker, report=report)
        assert r.status_code == 400, r.text
        assert r.json()["code"] == "task.escalation_invalid"
        report["proposal"] = "split the importer from the exporter"
        r = await _to(c, cli, tid, states["todo"]["id"], worker_id=worker, report=report)
        assert r.status_code == 200, r.text

        st = (await c.get("/tasks/escalations", headers=cli, params={"task_id": tid})).json()
        assert st["waiting"] is True
        # Counted since it came back: the one that brought it back is in the detail.
        assert (st["failures"], st["threshold"]) == (0, 1)
        assert st["escalations"][0]["detail"]["failures"] == 1
        assert st["escalations"][0]["reason"] == "rounds"
        assert st["escalations"][0]["proposal"] == "split the importer from the exporter"
        r = await c.post(f"/tasks/{tid}/leases", headers=cli, json={"worker_id": worker})
        assert r.status_code == 409, r.text
        assert r.json()["code"] == "task.escalated"

        resolve = {"task_id": tid, "resolution": "split it"}
        r = await c.post("/tasks/escalation/resolve", headers=cli, json=resolve)
        assert r.status_code == 403, r.text
        r = await c.post("/tasks/escalation/resolve", headers=owner, json=resolve)
        assert r.status_code == 200, r.text
        assert r.json()["resolution"] == "split it"

        budget = {"task_id": tid, "tokens": 5000, "credits": None, "seconds": 3600}
        r = await c.post("/tasks/budget", headers=cli, json=budget)
        assert r.status_code == 403, r.text
        r = await c.post("/tasks/budget", headers=owner, json=budget)
        assert r.status_code == 200, r.text
        st = (await c.get("/tasks/escalations", headers=owner, params={"task_id": tid})).json()
        assert st["waiting"] is False
        assert st["budget"] == {"tokens": 5000, "credits": None, "seconds": 3600}


async def test_mcp_escalates_and_does_not_resolve() -> None:
    from mycelium_mcp import tools_tasks
    from mycelium_mcp.server import task_lease_acquire, worker_open

    async with admin_session() as s:
        su = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="MCP ESCALATION",
        )
    assert su.token is not None
    org = str(su.org_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = {
            "Authorization": f"Bearer {su.token}",
            "X-Workspace-Id": org,
            "X-Workspace-Role": "owner",
        }
        states = await _station_workflow(c, owner)
        tid = await _task(c, owner)
        r = await _to(c, owner, tid, states["in_progress"]["id"])
        assert r.status_code == 200, r.text
    async with tenant_session(org, str(su.user_id)) as s:
        raw = (await tokens_svc.mint(s, org_id=su.org_id, actor_id=su.user_id, name="a")).raw

    tools = tools_tasks.TOOLS
    async with as_agent(raw):
        worker = (await worker_open(token="", org_id=""))["worker_id"]
        await task_lease_acquire(token="", org_id="", task_id=tid, worker_id=worker)
        esc = await tools["escalate_task"](
            token="",
            org_id="",
            task_id=tid,
            reason="scope",
            proposal="drop the PDF half",
            worker_id=worker,
        )
        assert esc["reason"] == "scope"
        st = await tools["task_escalations"](token="", org_id="", task_id=tid)
        assert st["waiting"] is True
        # Resolving is a person's act: the tool proposes it for the person
        # to confirm, and nothing is resolved (task 6568cd4d).
        proposed = await tools_person_acts.TOOLS["resolve_escalation"](
            token="", org_id="", task_id=tid, resolution="ok"
        )
        assert proposed["status"] == "pending", proposed
        st = await tools["task_escalations"](token="", org_id="", task_id=tid)
        assert st["waiting"] is True
        again = await _call(task_lease_acquire, token="", org_id="", task_id=tid, worker_id=worker)
        assert again == "task.escalated"


@pytest.fixture
def _runner() -> Iterator[CliRunner]:
    yield CliRunner()


async def test_the_cli_escalates_and_shows_why(
    monkeypatch: pytest.MonkeyPatch, _runner: CliRunner
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _station_workflow(c, owner)
        cli = await _cli_token(c, owner)
        tid = await _task(c, owner)
        r = await _to(c, owner, tid, states["in_progress"]["id"])
        assert r.status_code == 200, r.text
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

        escalated = await asyncio.to_thread(
            run, tasks_cmd.app, "escalate", tid, "spec", "--proposal", "read fast as p95<200ms"
        )
        assert escalated.exit_code == 0, escalated.output
        shown = await asyncio.to_thread(run, tasks_cmd.app, "escalation", tid)
        assert shown.exit_code == 0, shown.output
        assert "waiting for a person" in shown.stdout
        assert "spec" in shown.stdout and "read fast as p95<200ms" in shown.stdout
