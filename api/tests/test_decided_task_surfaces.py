"""Every surface that reads or takes a task a person decided is not to be
done says so (task 76a015d2): REST, the MCP tools and the CLI, against the
real app. The rule is ``services.person_decisions``' and is tested there;
asserted here is that each door carries the decision and the way through."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from test_move_on_stale_version import _signed_up  # type: ignore[import-not-found]
from test_verification_record_surfaces import (  # type: ignore[import-not-found]
    _Bridge,
    _cli_token,
    _owner,
    _task,
)
from tests_helpers import as_agent
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.cmds import worker as worker_cmd
from mycelium_cli.http import CLIError
from mycelium_core.db import tenant_session
from mycelium_core.services import agent_tokens as tokens_svc

WHY = "Too soon: the interface would describe what we are about to change."


async def _decide(c: AsyncClient, owner: dict[str, str], *tids: str) -> str:
    r = await c.post(
        "/tasks/decisions",
        headers=owner,
        json={"kind": "wontfix", "task_ids": list(tids), "reason": WHY},
    )
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


async def test_rest_shows_the_decision_and_refuses_the_take_for_work() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        cli = await _cli_token(c, owner)
        decided, other = await _task(c, owner), await _task(c, owner)
        decision = await _decide(c, owner, decided)
        r = await c.post("/tasks/workers", headers=cli, json={"label": "one"})
        worker = r.json()["id"]

        read = (await c.get(f"/tasks/{decided}", headers=cli)).json()["decided_against"]
        assert (read["decision_id"], read["reason"]) == (decision, WHY)
        assert (await c.get(f"/tasks/{other}", headers=cli)).json()["decided_against"] is None
        listed = {
            t["id"]: t["decided_against"] for t in (await c.get("/tasks", headers=cli)).json()
        }
        assert listed[other] is None
        assert listed[decided]["decision_id"] == decision

        r = await c.post(f"/tasks/{decided}/leases", headers=cli, json={"worker_id": worker})
        assert r.status_code == 409, r.text
        assert r.json()["code"] == "task.decided_against"
        assert r.json()["params"]["decision_id"] == decision
        assert WHY in r.json()["detail"]
        r = await c.post(
            f"/tasks/{decided}/leases",
            headers=cli,
            json={"worker_id": worker, "decision_id": decision},
        )
        assert r.status_code == 200, r.text
        assert r.json()["context"]["sections"][0] == "decision"

        # Withdrawn by the person, it is an ordinary task again.
        r = await c.post("/tasks/decisions/revoke", headers=owner, json={"decision_id": decision})
        assert r.is_success, r.text
        assert (await c.get(f"/tasks/{decided}", headers=cli)).json()["decided_against"] is None


async def test_a_guest_reads_that_it_was_decided_and_not_why() -> None:
    """A guest reads a task and not the decisions about it, whose words may
    be about tasks of another project: the read of the task opens no way
    round ``GET /tasks/decisions``."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        tid = await _task(c, owner)
        decision = await _decide(c, owner, tid)
        guest = {**owner, "X-Workspace-Role": "guest"}
        r = await c.get("/tasks/decisions", headers=guest, params={"task_id": tid})
        assert r.status_code == 403, r.text
        r = await c.get(f"/tasks/{tid}", headers=guest)
        assert r.status_code == 200, r.text
        shown = r.json()["decided_against"]
        assert shown["decision_id"] == decision
        assert (shown["reason"], shown["reason_withheld"]) == ("", True)
        assert WHY not in r.text


async def test_mcp_shows_the_decision_and_takes_the_task_only_citing_it() -> None:
    from mycelium_mcp.gateway import execute_tool

    org, user, owner = await _signed_up()
    async with tenant_session(str(org), str(user)) as s:
        raw = (await tokens_svc.mint(s, org_id=org, actor_id=user, name="a")).raw
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        tid = await _task(c, owner)
        decision = await _decide(c, owner, tid)
    async with as_agent(raw):
        worker = (await execute_tool("worker_open", {"label": "one"}))["worker_id"]
        got = await execute_tool("get_task", {"task_id": tid})
        assert got["decided_against"]["decision_id"] == decision
        assert got["decided_against"]["reason"] == WHY
        # Before the description, which is where a reader may stop.
        assert list(got).index("decided_against") == 2, list(got)

        take: dict[str, Any] = {"task_id": tid, "worker_id": worker}
        err = (await execute_tool("task_lease_acquire", take))["error"]
        assert err["code"] == "task.decided_against", err
        assert WHY in err["detail"]
        taken = await execute_tool("task_lease_acquire", {**take, "decision_id": decision})
        assert "error" not in taken, taken
        assert taken["context"]["sections"][0] == "decision"
        assert WHY in taken["context"]["text"]


async def test_the_cli_shows_the_decision_and_takes_the_task_only_citing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        cli = await _cli_token(c, owner)
        tid = await _task(c, owner)
        decision = await _decide(c, owner, tid)
        loop = asyncio.get_running_loop()

        @contextlib.contextmanager
        def _client(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
            with httpx.Client(transport=_Bridge(loop, c), base_url="http://t", headers=cli) as k:
                yield k

        monkeypatch.setattr(tasks_cmd, "client", _client)
        monkeypatch.setattr(worker_cmd, "client", _client)
        monkeypatch.delenv(worker_cmd.ENV_VAR, raising=False)
        runner = CliRunner()

        def run(app: Any, *args: str) -> Any:
            return runner.invoke(app, list(args), catch_exceptions=False)

        shown = await asyncio.to_thread(run, tasks_cmd.app, "show", tid)
        assert shown.exit_code == 0, shown.output
        said = " ".join(shown.output.split())
        assert "Decided not to be done" in said
        assert decision in said
        assert WHY in said

        opened = await asyncio.to_thread(run, worker_cmd.app, "open")
        worker = opened.stdout.strip().split("=", 1)[1].strip("'\"")
        with pytest.raises(CLIError) as refused:
            await asyncio.to_thread(run, tasks_cmd.app, "take", tid, "--worker", worker)
        assert "task.decided_against" in str(refused.value)
        assert WHY in str(refused.value)
        taken = await asyncio.to_thread(
            run, tasks_cmd.app, "take", tid, "--worker", worker, "--decision", decision
        )
        assert taken.exit_code == 0, taken.output
        assert WHY in " ".join(taken.output.split())
