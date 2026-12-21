"""The handoff on every surface (docs/adr/0125): REST and MCP refuse the same
exits with the same code, write the same form and read it back with what
lives outside the hub first; the CLI sends what the API takes."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import pathlib
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from test_lease_lost_surfaces import (  # type: ignore[import-not-found]
    _call,
    _setup,
    _take,
    _worker,
)
from test_verification_record_surfaces import _Bridge  # type: ignore[import-not-found]
from tests_helpers import as_agent, handoff_body
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.http import WORKER_HEADER, Client

_OUTSIDE = [{"what": "CI run 812", "state": "running", "command": "gh run view 812"}]


async def _verify_state(c: AsyncClient, h: dict[str, str], tid: str) -> tuple[str, int]:
    states = (await c.get(f"/tasks/{tid}/states", headers=h)).json()
    task = (await c.get(f"/tasks/{tid}", headers=h)).json()
    return next(s["id"] for s in states if s["checks_work"]), task["version"]


async def test_rest_refuses_the_exits_then_lets_them_through() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, raw, tid, _user = await _setup(c)
        agent = {"Authorization": f"Bearer {raw}", "X-Workspace-Id": owner["X-Workspace-Id"]}
        w = await _worker(c, agent, "A")
        as_w = {**agent, WORKER_HEADER: w}
        await _take(c, agent, tid, w)
        state, version = await _verify_state(c, owner, tid)
        move = {"state_id": state, "expected_version": version, "worker_id": w}

        for path, body in (
            (f"/tasks/{tid}/state", move),
            (f"/tasks/{tid}/leases/release", {"worker_id": w}),
            (f"/tasks/workers/{w}/close", None),
        ):
            r = await c.post(path, headers=agent, json=body)
            assert r.status_code == 409, (path, r.text)
            assert r.json()["code"] == "task.handoff_missing", path
            assert "/tasks/handoff" in r.json()["detail"], path
        it = await c.post(
            f"/tasks/{tid}/state", headers={**agent, "Accept-Language": "it"}, json=move
        )
        assert "consegna" in it.json()["detail"], it.text

        r = await c.get("/tasks/handoff", headers=agent, params={"task_id": tid})
        assert r.json() == {"handoff": None, "of_no_task": None}
        r = await c.post(
            "/tasks/handoff",
            headers=as_w,
            json={**handoff_body("the work"), "task_id": tid, "outside": _OUTSIDE},
        )
        assert r.status_code == 200, r.text
        got = (await c.get("/tasks/handoff", headers=agent, params={"task_id": tid})).json()
        assert got["handoff"] == r.json()
        assert next(iter(got["handoff"])) == "outside"
        assert got["handoff"]["outside"] == _OUTSIDE
        assert got["handoff"]["reread_first"]
        assert (got["handoff"]["worker_id"], got["handoff"]["this_round"]) == (w, True)

        r = await c.post(f"/tasks/{tid}/state", headers=agent, json=move)
        assert r.status_code == 200, r.text


async def test_rest_reads_a_handoff_typed_in_the_work_note_and_names_one_of_no_task() -> None:
    """What a person does from the web: a work note opened from the task and
    written in is the task's handoff; one written in before the note was
    linked is no task's, and the read and the refusal both say where it is.

    The first half observed failing on 2026-12-21 on 2f167276."""
    handoff = "\n\n".join(
        f"## {h}\n\ntyped" for h in ("Done", "Remaining", "Decided", "Doubts", "Outside the hub")
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, raw, tid, _user = await _setup(c)
        agent = {"Authorization": f"Bearer {raw}", "X-Workspace-Id": owner["X-Workspace-Id"]}
        w = await _worker(c, agent, "A")
        await _take(c, agent, tid, w)
        r = await c.post("/notes", headers=owner, json={"kind": "text", "text": handoff})
        assert r.status_code in (200, 201), r.text
        stray = r.json()["id"]
        r = await c.patch(
            f"/notes/{stray}",
            headers=owner,
            json={"expected_version": r.json()["version"], "task_id": tid},
        )
        assert r.status_code == 200, r.text
        got = (await c.get("/tasks/handoff", headers=agent, params={"task_id": tid})).json()
        assert got["handoff"] is None and got["of_no_task"]["note_id"] == stray
        assert stray in got["of_no_task"]["message"]
        r = await c.post(f"/tasks/{tid}/leases/release", headers=agent, json={"worker_id": w})
        assert r.status_code == 409 and r.json()["code"] == "task.handoff_missing", r.text
        assert got["of_no_task"]["part_id"] in r.json()["detail"]

        r = await c.post(f"/tasks/{tid}/notes", headers=owner, json={"title": "work"})
        assert r.status_code in (200, 201), r.text
        work = r.json()["id"]
        r = await c.patch(
            f"/notes/{work}",
            headers=owner,
            json={"expected_version": r.json()["version"], "text": handoff},
        )
        assert r.status_code == 200, r.text
        got = (await c.get("/tasks/handoff", headers=agent, params={"task_id": tid})).json()
        assert got["handoff"]["note_id"] == work and got["of_no_task"] is None


async def test_a_person_over_rest_is_asked_for_nothing() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, _raw, tid, _user = await _setup(c)
        w = await _worker(c, owner, "P")
        await _take(c, owner, tid, w)
        r = await c.post(f"/tasks/{tid}/leases/release", headers=owner, json={"worker_id": w})
        assert r.status_code == 200, r.text
        state, version = await _verify_state(c, owner, tid)
        r = await c.post(
            f"/tasks/{tid}/state",
            headers=owner,
            json={"state_id": state, "expected_version": version},
        )
        assert r.status_code == 200, r.text


async def test_mcp_refuses_the_exits_then_lets_them_through() -> None:
    from mycelium_mcp.gateway import execute_tool
    from mycelium_mcp.server import set_task_state, task_lease_release, worker_close

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, raw, tid, _user = await _setup(c)
        agent = {"Authorization": f"Bearer {raw}", "X-Workspace-Id": owner["X-Workspace-Id"]}
        w = await _worker(c, agent, "A")
        await _take(c, agent, tid, w)
        state, version = await _verify_state(c, owner, tid)
    auth: dict[str, Any] = {"token": "", "org_id": ""}
    move = {"task_id": tid, "expected_version": version, "state_id": state, "worker_id": w}
    async with as_agent(raw):
        assert await _call(set_task_state, **auth, **move) == "task.handoff_missing"
        assert (
            await _call(task_lease_release, **auth, task_id=tid, worker_id=w)
            == "task.handoff_missing"
        )
        assert await _call(worker_close, **auth, worker_id=w) == "task.handoff_missing"
        written = await execute_tool(
            "task_handoff_write",
            {**handoff_body("the work"), "task_id": tid, "worker_id": w, "outside": _OUTSIDE},
        )
        read = await execute_tool("task_handoff_get", {"task_id": tid})
        assert read["handoff"]["part_id"] == written["part_id"]
        assert next(iter(read["handoff"])) == "outside"
        assert read["handoff"]["outside"][0]["command"] == "gh run view 812"
        moved = await set_task_state(**auth, **move)
    assert moved["task_id"]


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_a_task_that_is_not_there(method: str) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, *_ = await _setup(c)
        ghost = str(uuid.uuid4())
        if method == "GET":
            r = await c.get("/tasks/handoff", headers=owner, params={"task_id": ghost})
        else:
            r = await c.post(
                "/tasks/handoff", headers=owner, json={**handoff_body(), "task_id": ghost}
            )
        assert r.status_code == 404, r.text


async def test_the_cli_is_refused_writes_its_handoff_and_moves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """The whole path against the real app. The move takes the task for
    itself; refused for want of a handoff it cannot give it back, so what it
    took ends within the shortest lease instead of the hour a take grants."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, raw, tid, _user = await _setup(c)
        cli = {"Authorization": f"Bearer {raw}", "X-Workspace-Id": owner["X-Workspace-Id"]}
        w = await _worker(c, cli, "term")
        states = (await c.get(f"/tasks/{tid}/states", headers=owner)).json()
        station = next(s["name"] for s in states if s["checks_work"])
        loop = asyncio.get_running_loop()

        @contextlib.contextmanager
        def _client(*_a: Any, **_k: Any) -> Iterator[Client]:
            with Client(transport=_Bridge(loop, c), base_url="http://t", headers=cli) as sc:
                yield sc

        monkeypatch.setattr(tasks_cmd, "client", _client)

        async def run(*args: str) -> Any:
            return await asyncio.to_thread(CliRunner().invoke, tasks_cmd.app, list(args))

        refused = await run("to", tid, station, "--worker", w)
        assert refused.exit_code != 0
        assert "handoff-write" in str(refused.exception) + refused.output
        (lease,) = (await c.get(f"/tasks/{tid}/leases", headers=owner)).json()
        left = dt.datetime.fromisoformat(lease["expires_at"]) - dt.datetime.now(dt.UTC)
        assert left <= dt.timedelta(seconds=60)

        nothing = await run("handoff", tid)
        assert nothing.exit_code == 0, nothing.output
        whole = tmp_path / "handoff.json"
        whole.write_text(json.dumps({**handoff_body("from a file"), "remaining": "[next] step"}))
        for said in (
            ("--file", str(whole)),
            ("--done", "typed", "--outside", "CI 812::running::gh run view 812 --json a::b"),
        ):
            wrote = await run("handoff-write", tid, "--worker", w, *said)
            assert wrote.exit_code == 0, (wrote.output, wrote.exception)
        read = await run("handoff", tid)
        assert read.output.index("gh run view 812 --json a::b") < read.output.index("typed")

        moved = await run("to", tid, station, "--worker", w)
        assert moved.exit_code == 0, (moved.output, moved.exception)
