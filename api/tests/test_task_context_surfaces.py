"""The context of a take is the same on every surface (docs/adr/0126): REST,
MCP and the CLI return what ``task_context.compose_task_context`` composes."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from test_lease_lost_surfaces import (  # type: ignore[import-not-found]
    _lose,
    _setup,
    _worker,
)
from test_verification_record_surfaces import _Bridge  # type: ignore[import-not-found]
from tests_helpers import as_agent, handoff_body
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.http import WORKER_HEADER, Client
from mycelium_core.db import tenant_session
from mycelium_core.models.task_handoff import HandoffStatus, TaskHandoff
from mycelium_core.services import task_context as svc

DESCRIPTION = "SENTINEL-WHAT make the reader select by name"
BEFORE = "SENTINEL-BEFORE the schema is ready"


async def _ready(c: AsyncClient) -> tuple[dict[str, str], dict[str, str], str, str, str, str]:
    """A task in work with a description, and the agent's headers."""
    owner, raw, tid, user = await _setup(c)
    task = (await c.get(f"/tasks/{tid}", headers=owner)).json()
    r = await c.patch(
        f"/tasks/{tid}",
        headers=owner,
        json={"description": DESCRIPTION, "expected_version": task["version"]},
    )
    assert r.status_code == 200, r.text
    org = owner["X-Workspace-Id"]
    agent = {"Authorization": f"Bearer {raw}", "X-Workspace-Id": org}
    return owner, agent, raw, tid, user, org


async def _incoming(org: str, user: str, tid: str, predecessor: str) -> uuid.UUID:
    async with tenant_session(org, user) as s:
        row = TaskHandoff(
            org_id=uuid.UUID(org),
            predecessor_task_id=uuid.UUID(predecessor),
            successor_task_id=uuid.UUID(tid),
            message=BEFORE,
            status=HandoffStatus.pending,
        )
        s.add(row)
        await s.flush()
        return row.id


async def _status(org: str, user: str, handoff: uuid.UUID) -> HandoffStatus:
    async with tenant_session(org, user) as s:
        return (
            await s.execute(select(TaskHandoff.status).where(TaskHandoff.id == handoff))
        ).scalar_one()


async def _composed(org: str, user: str, tid: str, worker: str) -> dict[str, Any]:
    async with tenant_session(org, user) as s:
        got = await svc.compose_task_context(
            s,
            org_id=uuid.UUID(org),
            actor_id=uuid.UUID(user),
            task_id=uuid.UUID(tid),
            worker_id=uuid.UUID(worker),
        )
    return got.model_dump(mode="json")


async def test_every_take_returns_the_one_context() -> None:
    from mycelium_mcp.server import task_lease_acquire, task_pull

    auth: dict[str, Any] = {"token": "", "org_id": ""}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, agent, raw, tid, user, org = await _ready(c)
        state = (await c.get(f"/tasks/{tid}", headers=owner)).json()["state_id"]
        w = await _worker(c, agent, "A")
        r = await c.post(
            "/tasks/handoff", headers=owner, json={**handoff_body("SENTINEL-DONE"), "task_id": tid}
        )
        assert r.status_code == 200, r.text
        want = await _composed(org, user, tid, w)
        assert DESCRIPTION in want["text"] and "SENTINEL-DONE" in want["text"]

        r = await c.post(f"/tasks/{tid}/leases", headers=agent, json={"worker_id": w})
        assert r.status_code == 200, r.text
        assert r.json()["context"] == want
        await _lose(org, user, tid)
        r = await c.post(
            "/tasks/leases/pull", headers=agent, json={"worker_id": w, "state_id": state}
        )
        assert r.status_code == 200, r.text
        assert r.json()["context"] == want
        await _lose(org, user, tid)

        # MCP leaves the empty fields out of an answer.
        lean = {k: v for k, v in want.items() if v is not None}
        async with as_agent(raw):
            took = await task_lease_acquire(**auth, task_id=tid, worker_id=w)
            assert took["context"] == lean
        await _lose(org, user, tid)
        async with as_agent(raw):
            pulled = await task_pull(**auth, state_id=state, worker_id=w)
        assert pulled["context"] == lean
        # Sent once: the context holds it whole.
        assert "description" not in pulled["task"]


async def test_a_person_over_rest_and_a_caller_that_declines_get_none() -> None:
    from mycelium_mcp.server import task_lease_acquire, task_pull

    auth: dict[str, Any] = {"token": "", "org_id": ""}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, agent, raw, tid, user, org = await _ready(c)
        other = (await c.post("/tasks", headers=owner, json={"title": "before"})).json()["id"]
        handoff = await _incoming(org, user, tid, other)
        state = (await c.get(f"/tasks/{tid}", headers=owner)).json()["state_id"]
        person, w = await _worker(c, owner, "P"), await _worker(c, agent, "A")
        for headers, body in (
            (owner, {"worker_id": person}),
            (agent, {"worker_id": w, "include_context": False}),
        ):
            r = await c.post(f"/tasks/{tid}/leases", headers=headers, json=body)
            assert r.status_code == 200 and r.json()["context"] is None, r.text
            await _lose(org, user, tid)
        async with as_agent(raw):
            took = await task_lease_acquire(**auth, task_id=tid, worker_id=w, include_context=False)
            assert "context" not in took
        await _lose(org, user, tid)
        async with as_agent(raw):
            got = await task_pull(**auth, state_id=state, worker_id=w, include_context=False)
        assert "context" not in got and got["task"]["description"] == DESCRIPTION
        assert await _status(org, user, handoff) is HandoffStatus.pending


async def test_the_cli_takes_and_prints_the_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """A move holds the task for itself: it reads nothing for anybody, so it
    leaves what the predecessors say to the worker that takes the task.
    Observed failing on 2026-12-19 without ``include_context`` false in the
    move's hold: the handoff was consumed and never shown."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, agent, _raw, tid, user, org = await _ready(c)
        other = (await c.post("/tasks", headers=owner, json={"title": "before"})).json()["id"]
        handoff = await _incoming(org, user, tid, other)
        w = await _worker(c, agent, "term")
        states = (await c.get(f"/tasks/{tid}/states", headers=owner)).json()
        station = next(s["name"] for s in states if s["checks_work"])
        loop = asyncio.get_running_loop()

        @contextlib.contextmanager
        def _client(*_a: Any, **_k: Any) -> Iterator[Client]:
            with Client(transport=_Bridge(loop, c), base_url="http://t", headers=agent) as sc:
                yield sc

        monkeypatch.setattr(tasks_cmd, "client", _client)

        async def run(*args: str) -> Any:
            return await asyncio.to_thread(CliRunner().invoke, tasks_cmd.app, [*args])

        r = await c.post(
            "/tasks/handoff",
            headers={**agent, WORKER_HEADER: w},
            json={**handoff_body("SENTINEL-DONE"), "task_id": tid},
        )
        assert r.status_code == 200, r.text
        moved = await run("to", tid, station, "--worker", w)
        assert moved.exit_code == 0, (moved.output, moved.exception)
        assert await _status(org, user, handoff) is HandoffStatus.pending

        checker = await _worker(c, agent, "other")
        took = await run("take", tid, "--worker", checker)
        assert took.exit_code == 0, (took.output, took.exception)
        for said in (DESCRIPTION, BEFORE, "SENTINEL-DONE"):
            assert said in took.output
        assert await _status(org, user, handoff) is HandoffStatus.consumed
        await _lose(org, user, tid)
        pulled = await run("pull", station, "--worker", checker, "--no-context")
        assert pulled.exit_code == 0, (pulled.output, pulled.exception)
        assert DESCRIPTION not in pulled.output
        unknown = await run("pull", "nowhere", "--worker", checker)
        assert unknown.exit_code != 0
