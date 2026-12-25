"""The record of a verification on every surface (docs/adr/0103): the REST
routes, the MCP tools and the CLI's commands, each against the real app.

The record is written in one place (``tasks.set_state`` through
``services.verifications``); what is asserted here is that each door that
writes a row carries what the row needs (the worker's model, the report,
the cost) and that each door that reads it returns it, so a surface that
dropped a field fails here rather than recording a check without it.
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
from tests_helpers import as_agent
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.cmds import worker as worker_cmd
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.services import agent_tokens as tokens_svc
from mycelium_core.services.auth import signup


class _Bridge(httpx.BaseTransport):
    """The CLI's synchronous client, served by the app on the test's loop
    (the same bridge as ``test_verification_surfaces``)."""

    def __init__(self, loop: asyncio.AbstractEventLoop, ac: AsyncClient) -> None:
        self.loop = loop
        self.ac = ac

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        req = self.ac.build_request(
            request.method,
            str(request.url),
            headers={k: v for k, v in request.headers.items() if k.lower() != "host"},
            content=request.read(),
        )
        r = asyncio.run_coroutine_threadsafe(self.ac.send(req), self.loop).result()
        return httpx.Response(r.status_code, headers=r.headers, content=r.content)


async def _owner(c: AsyncClient) -> dict[str, str]:
    su = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "RECORD",
            },
        )
    ).json()
    return {
        "Authorization": f"Bearer {su['token']}",
        "X-Workspace-Id": su["workspace_id"],
        "X-Workspace-Role": "owner",
    }


async def _cli_token(c: AsyncClient, owner: dict[str, str]) -> dict[str, str]:
    r = await c.post("/agent-tokens", headers=owner, json={"name": "cli", "scope": "cli"})
    assert r.status_code in (200, 201), r.text
    return {"Authorization": f"Bearer {r.json()['raw']}", "X-Workspace-Id": owner["X-Workspace-Id"]}


async def _station_workflow(c: AsyncClient, owner: dict[str, str]) -> dict[str, dict[str, Any]]:
    wf = next(w for w in (await c.get("/workflows", headers=owner)).json() if w["is_default"])
    states = (await c.get(f"/workflows/{wf['id']}/states", headers=owner)).json()
    edits = [{k: s[k] for k in ("id", "name", "ord", "is_initial", "is_terminal")} for s in states]
    edits += [{"name": "verify", "ord": 10, "checks_work": True}]
    pairs = [
        ("todo", "in_progress"),
        ("in_progress", "verify"),
        ("verify", "done"),
        ("verify", "todo"),
        ("done", "todo"),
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


async def _task(c: AsyncClient, h: dict[str, str]) -> str:
    r = await c.post("/tasks", headers=h, json={"title": "t"})
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


async def _to(
    c: AsyncClient, h: dict[str, str], tid: str, state_id: str, **extra: Any
) -> httpx.Response:
    version = (await c.get(f"/tasks/{tid}", headers=h)).json()["version"]
    return await c.post(
        f"/tasks/{tid}/state",
        headers=h,
        json={"state_id": state_id, "expected_version": version, **extra},
    )


async def _into_station(
    c: AsyncClient, owner: dict[str, str], states: dict[str, dict[str, Any]], tid: str
) -> None:
    for name in ("in_progress", "verify"):
        r = await _to(c, owner, tid, states[name]["id"])
        assert r.status_code == 200, r.text


SHA = "abcdef0123456789abcdef0123456789abcdef01"


async def test_rest_writes_and_reads_the_record() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _station_workflow(c, owner)
        cli = await _cli_token(c, owner)
        r = await c.post(
            "/tasks/workers",
            headers=cli,
            json={"label": "checker", "model": "model-b", "provider": "q"},
        )
        assert r.status_code == 200, r.text
        assert (r.json()["model"], r.json()["provider"]) == ("model-b", "q")
        worker = r.json()["id"]

        tid = await _task(c, owner)
        await _into_station(c, owner, states, tid)
        assert (
            await c.post(f"/tasks/{tid}/leases", headers=cli, json={"worker_id": worker})
        ).is_success
        # Sending work back without a cause is refused, with the rule's code.
        r = await _to(c, cli, tid, states["todo"]["id"], worker_id=worker)
        assert r.status_code == 400, r.text
        assert r.json()["code"] == "task.check_report_invalid"
        # A malformed report is refused by the schema, before the rule.
        r = await _to(
            c, cli, tid, states["todo"]["id"], worker_id=worker, report={"sha": "not-a-sha"}
        )
        assert r.status_code == 422, r.text
        r = await _to(
            c,
            cli,
            tid,
            states["todo"]["id"],
            worker_id=worker,
            report={
                "sha": SHA,
                "cause": "implementation",
                "commands": [{"command": "make test", "exit_code": 2}],
            },
            cost={"tokens": 900, "credits": "0.5"},
        )
        assert r.status_code == 200, r.text

        await _into_station(c, owner, states, tid)
        assert (
            await c.post(f"/tasks/{tid}/leases", headers=cli, json={"worker_id": worker})
        ).is_success
        r = await _to(c, cli, tid, states["done"]["id"], worker_id=worker, report={"sha": SHA})
        assert r.status_code == 200, r.text
        r = await _to(c, owner, tid, states["todo"]["id"])
        assert r.status_code == 200, r.text

        rows = (await c.get("/tasks/checks", headers=owner, params={"task_id": tid})).json()
        assert [(x["outcome"], x["cause"], x["model"]) for x in rows] == [
            ("todo", "implementation", "model-b"),
            ("done", None, "model-b"),
        ]
        assert rows[0]["commands"] == [
            {"command": "make test", "exit_code": 2, "checked_count": None}
        ]
        assert (rows[0]["cost_tokens"], rows[0]["sha"]) == (900, SHA)
        assert rows[1]["reopened_at"] is not None
        rates = (await c.get("/tasks/escape-rates", headers=owner)).json()
        assert [(x["model"], x["closed"], x["reopened"], x["rate"]) for x in rates] == [
            ("model-b", 1, 1, 1.0)
        ]


async def test_mcp_writes_and_reads_the_record() -> None:
    from mycelium_mcp import tools_tasks
    from mycelium_mcp.gateway import execute_tool
    from mycelium_mcp.server import get_task, task_lease_acquire, worker_open

    async with admin_session() as s:
        su = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="MCP RECORD",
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
        await _into_station(c, owner, states, tid)
    async with tenant_session(org, str(su.user_id)) as s:
        raw = (await tokens_svc.mint(s, org_id=su.org_id, actor_id=su.user_id, name="a")).raw

    async with as_agent(raw):
        opened = await worker_open(token="", org_id="", model="model-c", provider="r")
        assert (opened["model"], opened["provider"]) == ("model-c", "r")
        worker = opened["worker_id"]
        await task_lease_acquire(token="", org_id="", task_id=tid, worker_id=worker)
        task = await get_task(token="", org_id="", task_id=tid)
        move = {
            "task_id": tid,
            "expected_version": task["version"],
            "state_id": states["todo"]["id"],
            "worker_id": worker,
        }
        # A malformed report is refused by the schema, before the rule, as on
        # REST above: both take the core's model (task c1284cd8).
        refused = await execute_tool("set_task_state", {**move, "report": {"cause": "no-such"}})
        assert refused["error"]["code"] == "invalid_arguments"
        assert refused["error"]["wrong_values"]["report"]["at"] == "report.cause"
        assert "'spec'" in refused["error"]["wrong_values"]["report"]["why"]
        # And one the schema takes is judged by the rule, with the rule's code.
        assert (
            await _call(execute_tool, name="set_task_state", arguments=move)
            == "task.check_report_invalid"
        )
        moved = await execute_tool(
            "set_task_state",
            {**move, "report": {"cause": "tool", "sha": SHA}, "cost": {"tokens": 10}},
        )
        assert "error" not in moved, moved
        rows = await tools_tasks.TOOLS["task_checks"](token="", org_id="", task_id=tid)
        rates = await tools_tasks.TOOLS["check_escape_rates"](token="", org_id="")
    assert [(x["outcome"], x["cause"], x["model"], x["cost_tokens"]) for x in rows] == [
        ("todo", "tool", "model-c", 10)
    ]
    assert rates == []


@pytest.fixture
def _runner() -> Iterator[CliRunner]:
    yield CliRunner()


async def test_the_cli_writes_and_reads_the_record(
    monkeypatch: pytest.MonkeyPatch, _runner: CliRunner
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _station_workflow(c, owner)
        cli = await _cli_token(c, owner)
        tid = await _task(c, owner)
        await _into_station(c, owner, states, tid)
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

        opened = await asyncio.to_thread(
            run, worker_cmd.app, "open", "--model", "model-d", "--provider", "s"
        )
        assert opened.exit_code == 0, opened.output
        worker = opened.stdout.strip().split("=", 1)[1].strip("'\"")

        moved = await asyncio.to_thread(
            run,
            tasks_cmd.app,
            "to",
            tid,
            "todo",
            "--worker",
            worker,
            "--sha",
            SHA,
            "--ran",
            "1:make test",
            "--cause",
            "gate",
            "--tokens",
            "42",
        )
        assert moved.exit_code == 0, moved.output
        shown = await asyncio.to_thread(run, tasks_cmd.app, "checks", tid)
        assert shown.exit_code == 0, shown.output
        assert (
            "todo" in shown.stdout and "model-d" in shown.stdout and "cause: gate" in shown.stdout
        )
        assert "[1] make test" in shown.stdout

        await _into_station(c, owner, states, tid)
        closed = await asyncio.to_thread(
            run, tasks_cmd.app, "done", tid, "--worker", worker, "--sha", SHA
        )
        assert closed.exit_code == 0, closed.output
        escapes = await asyncio.to_thread(run, tasks_cmd.app, "escapes")
        assert escapes.exit_code == 0, escapes.output
        assert "model-d" in escapes.stdout and "closed    1" in escapes.stdout

    rows = await _checks(owner, tid)
    assert [(x["outcome"], x["cause"], x["cost_tokens"]) for x in rows] == [
        ("todo", "gate", 42),
        ("done", None, None),
    ]
    assert rows[0]["commands"] == [{"command": "make test", "exit_code": 1, "checked_count": None}]


async def _checks(owner: dict[str, str], tid: str) -> list[dict[str, Any]]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        got = (await c.get("/tasks/checks", headers=owner, params={"task_id": tid})).json()
    assert isinstance(got, list)
    return got


async def _call(fn: Any, **kwargs: Any) -> str:
    from mycelium_core.errors import DomainError

    try:
        got = await fn(**kwargs)
    except DomainError as exc:
        return exc.code.value
    error = got.get("error") if isinstance(got, dict) else None
    assert error is not None, got
    return str(error["code"])


# ----- a check that examined nothing (task 24fd10b4) ----------------------


async def test_every_surface_carries_checked_count_and_refuses_a_close_that_counted_nothing(
    monkeypatch: pytest.MonkeyPatch, _runner: CliRunner
) -> None:
    """Close.sym, ``ZERO_COUNT_NEVER_CLOSES``, on each door: REST, MCP and
    the CLI each refuse a close carrying a command that examined nothing
    with ``task.check_counted_nothing``, and each writes and reads back the
    count of a close that examined something, from the one definition
    (``AcceptanceCommand``)."""
    from mycelium_mcp import tools_tasks
    from mycelium_mcp.gateway import execute_tool
    from mycelium_mcp.server import get_task, task_lease_acquire, worker_open

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _station_workflow(c, owner)
        cli = await _cli_token(c, owner)
        worker = (
            await c.post("/tasks/workers", headers=cli, json={"label": "rest", "model": "m"})
        ).json()["id"]

        # REST
        tid = await _task(c, owner)
        await _into_station(c, owner, states, tid)
        assert (
            await c.post(f"/tasks/{tid}/leases", headers=cli, json={"worker_id": worker})
        ).is_success
        zero = {"command": "pytest -k gone", "exit_code": 5}
        r = await _to(
            c, cli, tid, states["done"]["id"], worker_id=worker, report={"commands": [zero]}
        )
        assert r.status_code == 400, r.text
        assert r.json()["code"] == "task.check_counted_nothing"
        r = await _to(
            c,
            cli,
            tid,
            states["done"]["id"],
            worker_id=worker,
            report={"commands": [{**zero, "checked_count": -1}]},
        )
        assert r.status_code == 422, r.text
        counted = {"command": "pytest core/tests", "exit_code": 0, "checked_count": 412}
        r = await _to(
            c, cli, tid, states["done"]["id"], worker_id=worker, report={"commands": [counted]}
        )
        assert r.status_code == 200, r.text
        rows = (await c.get("/tasks/checks", headers=owner, params={"task_id": tid})).json()
        assert [x["commands"] for x in rows] == [[counted]]

        # MCP
        mcp_tid = await _task(c, owner)
        await _into_station(c, owner, states, mcp_tid)
        raw = (
            await c.post("/agent-tokens", headers=owner, json={"name": "mcp", "scope": "agent"})
        ).json()["raw"]

        # CLI
        cli_tid = await _task(c, owner)
        await _into_station(c, owner, states, cli_tid)
        loop = asyncio.get_running_loop()

        @contextlib.contextmanager
        def _client(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
            with httpx.Client(transport=_Bridge(loop, c), base_url="http://t", headers=cli) as sc:
                yield sc

        monkeypatch.setattr(tasks_cmd, "client", _client)

        def run(*args: str) -> Any:
            return _runner.invoke(tasks_cmd.app, list(args), catch_exceptions=False)

        def refuse(*args: str) -> str:
            got = _runner.invoke(tasks_cmd.app, list(args), catch_exceptions=True)
            assert got.exit_code != 0
            return str(got.exception) + got.output

        assert (
            await c.post(f"/tasks/{cli_tid}/leases", headers=cli, json={"worker_id": worker})
        ).is_success
        refused = await asyncio.to_thread(
            refuse, "done", cli_tid, "--worker", worker, "--ran", "0/0:pytest core/tests"
        )
        assert "task.check_counted_nothing" in refused
        malformed = await asyncio.to_thread(
            refuse, "done", cli_tid, "--worker", worker, "--ran", "0/many:pytest"
        )
        assert "EXIT/COUNT:COMMAND" in malformed
        closed = await asyncio.to_thread(
            run, "done", cli_tid, "--worker", worker, "--ran", "0/412:pytest core/tests"
        )
        assert closed.exit_code == 0, closed.output
        shown = await asyncio.to_thread(run, "checks", cli_tid)
        assert "[0, 412 checked] pytest core/tests" in shown.stdout
        rows = (await c.get("/tasks/checks", headers=owner, params={"task_id": cli_tid})).json()
        assert [x["commands"] for x in rows] == [[counted]]

    async with as_agent(raw):
        opened = await worker_open(token="", org_id="", model="m", provider="p")
        mw = opened["worker_id"]
        await task_lease_acquire(token="", org_id="", task_id=mcp_tid, worker_id=mw)
        task = await get_task(token="", org_id="", task_id=mcp_tid)
        move = {
            "task_id": mcp_tid,
            "expected_version": task["version"],
            "state_id": states["done"]["id"],
            "worker_id": mw,
        }
        nothing = {"commands": [{"command": "pytest", "exit_code": 0, "checked_count": 0}]}
        refused_code = await _call(
            execute_tool, name="set_task_state", arguments={**move, "report": nothing}
        )
        assert refused_code == "task.check_counted_nothing"
        closed_by = await execute_tool(
            "set_task_state", {**move, "report": {"commands": [counted]}}
        )
        assert "error" not in closed_by, closed_by
        rows = await tools_tasks.TOOLS["task_checks"](token="", org_id="", task_id=mcp_tid)
    assert [x["commands"] for x in rows] == [[counted]]
