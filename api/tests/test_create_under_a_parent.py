"""A task is created under its parent in one call (task bfab455c).

Seen failing on 21a98664: ``create_task`` over MCP refused ``parent_task_id``
as an argument it does not take, so every task an agent created was born with
no parent and needed a second call its author did not know of. REST took it,
through a check of its own that ``update_task`` did not share.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from test_verification_record_surfaces import _Bridge  # type: ignore[import-not-found]
from tests_helpers import stdio_agent
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_mcp.gateway import execute_tool


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _person(c: AsyncClient) -> dict[str, str]:
    r = await c.post(
        "/auth/signup",
        json={
            "email": f"{uuid.uuid4().hex[:10]}@example.test",
            "password": "pw-strong-123",
            "workspace_name": "PARENTS",
        },
    )
    assert r.status_code == 200, r.text
    su = r.json()
    return {"Authorization": f"Bearer {su['token']}", "X-Workspace-Id": su["workspace_id"]}


async def _rest_create(c: AsyncClient, h: dict[str, str], **body: Any) -> dict[str, Any]:
    r = await c.post("/tasks", headers=h, json=body)
    assert r.status_code == 200, r.text
    made: dict[str, Any] = r.json()
    return made


async def _titles(c: AsyncClient, h: dict[str, str]) -> set[str]:
    return {t["title"] for t in (await c.get("/tasks", headers=h)).json()}


async def test_a_task_is_born_under_its_parent_on_both_surfaces() -> None:
    async with _client() as c:
        h = await _person(c)
        index = (await _rest_create(c, h, title="index"))["id"]
        by_rest = await _rest_create(c, h, title="by rest", parent_task_id=index)
        assert by_rest["parent_task_id"] == index

        await stdio_agent(h["Authorization"].removeprefix("Bearer "), h["X-Workspace-Id"])
        by_mcp = await execute_tool("create_task", {"title": "by mcp", "parent_task_id": index})
        # MCP answers an id by its first eight digits.
        assert by_mcp["parent_task_id"] == index[:8], by_mcp

        under = (await c.get("/tasks", headers=h, params={"parent_task_id": index})).json()
        assert {t["title"] for t in under} == {"by rest", "by mcp"}


async def test_the_cli_files_a_task_under_its_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _client() as c:
        h = await _person(c)
        index = (await _rest_create(c, h, title="index"))["id"]
        loop = asyncio.get_running_loop()

        def client(**_: Any) -> httpx.Client:
            return httpx.Client(transport=_Bridge(loop, c), base_url="http://t", headers=h)

        monkeypatch.setattr(tasks_cmd, "client", client)
        args = ["add", "by cli", "--parent", index[:8], "--no-editor"]
        added = await asyncio.to_thread(CliRunner().invoke, tasks_cmd.app, args)
        assert added.exit_code == 0, added.output
        under = (await c.get("/tasks", headers=h, params={"parent_task_id": index})).json()
        assert [t["title"] for t in under] == ["by cli"]


@pytest.mark.parametrize("which", ["another workspace's", "in the trash", "of no task"])
async def test_a_parent_update_task_refuses_is_refused_and_no_task_is_made(which: str) -> None:
    async with _client() as c:
        h = await _person(c)
        child = await _rest_create(c, h, title="child")
        if which == "another workspace's":
            parent = (await _rest_create(c, await _person(c), title="theirs"))["id"]
        elif which == "in the trash":
            binned = await _rest_create(c, h, title="binned")
            parent = binned["id"]
            r = await c.post(
                f"/tasks/{parent}/delete", headers=h, json={"expected_version": binned["version"]}
            )
            assert r.status_code == 200, r.text
        else:
            parent = str(uuid.uuid4())
        before = await _titles(c, h)

        updated = await c.patch(
            f"/tasks/{child['id']}",
            headers=h,
            json={"expected_version": child["version"], "parent_task_id": parent},
        )
        created = await c.post(
            "/tasks", headers=h, json={"title": "orphan", "parent_task_id": parent}
        )
        assert updated.status_code == 404, updated.text
        assert created.status_code == updated.status_code, created.text
        refusals = [{k: r.json()[k] for k in ("code", "detail")} for r in (created, updated)]
        assert refusals[0] == refusals[1]

        await stdio_agent(h["Authorization"].removeprefix("Bearer "), h["X-Workspace-Id"])
        by_mcp = await execute_tool("create_task", {"title": "orphan", "parent_task_id": parent})
        assert by_mcp["error"]["code"] == "task.not_found", by_mcp
        assert await _titles(c, h) == before
