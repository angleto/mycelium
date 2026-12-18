"""A worker that lost a task is refused the same way on every surface (task
648296e7, migration 0098, acceptance f and g), against the real app.

The rule is a trigger, so every door that reaches the database meets it;
what is asserted here is that each door turns the refusal into the same
answer: ``task.lease.fence_stale`` (409) naming who holds the task now, and
that the CLI, which writes through the REST routes naming its worker, shows
it and fails. ``X-Mycelium-Lease-Fence`` is the REST form of a fence presented
with a write; MCP has no argument for it (docs/adr/0063, amendment of
2026-12-15).

Observed failing on 2026-12-15, each mutant applied to the function of
migration 0098 in the test database and then restored: with the condition
on the last release replaced by ``true`` in ``task_write_lease_lost``, the
REST and MCP test and the CLI test failed (the fence test does not read that
branch); with the stamp of ``touched_at`` removed, the idle test failed.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, update
from test_verification_record_surfaces import (  # type: ignore[import-not-found]
    _Bridge,
    _call,
    _cli_token,
    _station_workflow,
    _task,
    _to,
)
from tests_helpers import as_agent, rest_handoff
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.http import WORKER_HEADER, Client
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.services import agent_tokens as tokens_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services.auth import signup

FENCE_HEADER = "X-Mycelium-Lease-Fence"


async def _lose(org: str, user: str, task_id: str) -> None:
    """The holder falls silent for its TTL, and the sweep ends its lease."""
    async with tenant_session(org, user) as s:
        await s.execute(
            update(TaskLease)
            .where(TaskLease.task_id == uuid.UUID(task_id), TaskLease.released_at.is_(None))
            .values(expires_at=func.now() - dt.timedelta(seconds=1))
        )
    async with tenant_session(org, user, actor_kind="system") as s:
        await leases_svc.sweep_expired(s)


async def _setup(c: AsyncClient) -> tuple[dict[str, str], str, str, str]:
    """A workspace, its owner's headers, an agent token, and a task in work."""
    async with admin_session() as s:
        su = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="LEASE LOST",
        )
    assert su.token is not None
    org, user = str(su.org_id), str(su.user_id)
    owner = {
        "Authorization": f"Bearer {su.token}",
        "X-Workspace-Id": org,
        "X-Workspace-Role": "owner",
    }
    states = await _station_workflow(c, owner)
    tid = await _task(c, owner)
    r = await _to(c, owner, tid, states["in_progress"]["id"])
    assert r.status_code == 200, r.text
    async with tenant_session(org, user) as s:
        raw = (await tokens_svc.mint(s, org_id=su.org_id, actor_id=su.user_id, name="a")).raw
    return owner, raw, tid, user


async def _worker(c: AsyncClient, agent: dict[str, str], label: str) -> str:
    r = await c.post("/tasks/workers", headers=agent, json={"label": label})
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


async def _take(c: AsyncClient, agent: dict[str, str], tid: str, worker: str) -> dict[str, Any]:
    r = await c.post(f"/tasks/{tid}/leases", headers=agent, json={"worker_id": worker})
    assert r.status_code == 200, r.text
    return dict(r.json())


async def test_rest_and_mcp_refuse_the_worker_that_lost_the_task() -> None:
    """Acceptance f."""
    from mycelium_mcp.server import add_comment

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, raw, tid, user = await _setup(c)
        org = owner["X-Workspace-Id"]
        agent = {"Authorization": f"Bearer {raw}", "X-Workspace-Id": org}
        a, b = await _worker(c, agent, "A"), await _worker(c, agent, "B")
        await _take(c, agent, tid, a)
        await _lose(org, user, tid)
        await _take(c, agent, tid, b)

        as_a = {**agent, WORKER_HEADER: a}
        r = await c.post(f"/tasks/{tid}/comments", headers=as_a, json={"body": "still on it"})
        assert r.status_code == 409, r.text
        assert r.json()["code"] == "task.lease.fence_stale"
        assert "Held now by: B." in r.json()["detail"], r.text

        async with as_agent(raw):
            code = await _call(
                add_comment, token="", org_id="", task_id=tid, body="still on it", worker_id=a
            )
        assert code == "task.lease.fence_stale"

        as_b = {**agent, WORKER_HEADER: b}
        r = await c.post(f"/tasks/{tid}/comments", headers=as_b, json={"body": "mine now"})
        assert r.status_code == 200, r.text


async def test_rest_refuses_a_write_presenting_the_fence_of_an_ended_possession() -> None:
    """Acceptance g over REST: A loses the task, B takes it and gives it
    back, A takes it again; a write with A's first fence in
    ``X-Mycelium-Lease-Fence`` is refused, one with the live fence passes,
    and a fence that is not a number is refused as stale."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, raw, tid, user = await _setup(c)
        org = owner["X-Workspace-Id"]
        agent = {"Authorization": f"Bearer {raw}", "X-Workspace-Id": org}
        a, b = await _worker(c, agent, "A"), await _worker(c, agent, "B")
        first = await _take(c, agent, tid, a)
        await _lose(org, user, tid)
        await _take(c, agent, tid, b)
        await rest_handoff(c, agent, tid, b)
        r = await c.post(f"/tasks/{tid}/leases/release", headers=agent, json={"worker_id": b})
        assert r.status_code == 200, r.text
        now = await _take(c, agent, tid, a)
        assert now["fence"] > first["fence"]

        as_a = {**agent, WORKER_HEADER: a}
        body = {"body": "late"}
        for fence in (str(first["fence"]), "x"):
            r = await c.post(
                f"/tasks/{tid}/comments", headers={**as_a, FENCE_HEADER: fence}, json=body
            )
            assert r.status_code == 409, r.text
            assert r.json()["code"] == "task.lease.fence_stale"
        r = await c.post(
            f"/tasks/{tid}/comments",
            headers={**as_a, FENCE_HEADER: str(now["fence"])},
            json={"body": "current"},
        )
        assert r.status_code == 200, r.text


async def test_the_cli_shows_the_refusal_and_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """Acceptance f, the CLI: ``tasks comment add`` as the worker that lost
    the task exits non-zero with the refusal naming the holder."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, _raw, tid, user = await _setup(c)
        org = owner["X-Workspace-Id"]
        cli = await _cli_token(c, owner)
        a, b = await _worker(c, cli, "A"), await _worker(c, cli, "B")
        await _take(c, cli, tid, a)
        await _lose(org, user, tid)
        await _take(c, cli, tid, b)
        loop = asyncio.get_running_loop()

        @contextlib.contextmanager
        def _client(*_a: Any, **_k: Any) -> Iterator[Client]:
            with Client(transport=_Bridge(loop, c), base_url="http://t", headers=cli) as sc:
                sc.worker = a
                yield sc

        monkeypatch.setattr(tasks_cmd, "client", _client)
        run = CliRunner().invoke
        lost = await asyncio.to_thread(run, tasks_cmd.app, ["comment", "add", tid, "-m", "late"])
        assert lost.exit_code != 0
        assert "Held now by: B." in str(lost.exception) + lost.output

        r = await c.get(f"/tasks/{tid}/comments", headers=owner)
        assert r.status_code == 200, r.text
        assert not [x for x in r.json() if x.get("body") == "late"]


async def test_every_surface_lists_a_live_holder_that_stopped_writing_as_idle() -> None:
    """Scope 1, last clause: the lease of a live worker that has not written
    on its task for longer than the idle threshold is listed with
    ``idle_since`` over REST and MCP; a write by the holder clears it."""
    from mycelium_mcp.server import task_leases_list

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, raw, tid, user = await _setup(c)
        org = owner["X-Workspace-Id"]
        agent = {"Authorization": f"Bearer {raw}", "X-Workspace-Id": org}
        a = await _worker(c, agent, "A")
        await _take(c, agent, tid, a)
        async with tenant_session(org, user) as s:
            await s.execute(
                update(TaskLease)
                .where(TaskLease.task_id == uuid.UUID(tid), TaskLease.released_at.is_(None))
                .values(touched_at=func.now() - dt.timedelta(hours=2))
            )

        r = await c.get("/tasks/leases", headers=owner)
        assert r.status_code == 200, r.text
        (row,) = [x for x in r.json() if x["task_id"] == tid]
        assert row["idle_since"] is not None and row["idle_since"] == row["touched_at"]
        async with as_agent(raw):
            (mcp_row,) = (await task_leases_list(token="", org_id="", task_id=tid))["items"]
        assert mcp_row["idle_since"] == mcp_row["touched_at"]

        as_a = {**agent, WORKER_HEADER: a}
        r = await c.post(f"/tasks/{tid}/comments", headers=as_a, json={"body": "back on it"})
        assert r.status_code == 200, r.text
        r = await c.get(f"/tasks/{tid}/leases", headers=owner)
        (row,) = r.json()
        assert row["idle_since"] is None and row["touched_at"] is not None
