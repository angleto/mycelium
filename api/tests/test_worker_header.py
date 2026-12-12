"""The worker over REST and from the CLI: ``X-Mycelium-Worker`` (task
06283377, docs/adr/0115).

The REST tenant dependencies accept the header once for every route and
``tenant_session`` validates it; the CLI sends ``$MYCELIUM_WORKER`` in it on
every write. These tests go through the real app.

Observed failing on the code before this change (integrate-2.6-b at
324e11ad, database at 0077), each test run against it on 2026-12-09: the
PATCH of an agent token naming no worker answered 200 where it is now 403
``task.write.needs_worker``; a closed worker's header was ignored (200, not
404 ``worker.not_found``); a lease taken with one worker in the body and
another in the header answered 200, not 422 ``worker.mismatch``; minting a
capability with ``worker_id`` was refused as an unexpected argument; and the
CLI had no client that sends the header (``mycelium_cli.http.Client`` did
not exist).
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
from httpx import AsyncClient
from sqlalchemy import select
from tests_helpers import StepUpTransport

from mycelium_api.main import app
from mycelium_cli.http import WORKER_HEADER, Client
from mycelium_core.db import tenant_session
from mycelium_core.i18n import MessageCode, render
from mycelium_core.models.entity_revision import EntityRevision


async def _owner(c: AsyncClient) -> dict[str, str]:
    su = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "WORKER-HEADER",
            },
        )
    ).json()
    return {
        "Authorization": f"Bearer {su['token']}",
        "X-Workspace-Id": su["workspace_id"],
        "X-Workspace-Role": "owner",
    }


async def _agent(c: AsyncClient, owner: dict[str, str]) -> dict[str, str]:
    r = await c.post("/agent-tokens", headers=_h(owner), json={"name": "cli", "scope": "cli"})
    assert r.status_code in (200, 201), r.text
    return {"Authorization": f"Bearer {r.json()['raw']}", "X-Workspace-Id": owner["X-Workspace-Id"]}


def _h(headers: dict[str, str], **extra: str) -> dict[str, str]:
    return {**headers, **extra}


async def _open_worker(c: AsyncClient, agent: dict[str, str]) -> str:
    r = await c.post("/tasks/workers", headers=agent, json={"label": "w"})
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


async def _task(c: AsyncClient, owner: dict[str, str]) -> dict[str, Any]:
    r = await c.post("/tasks", headers=_h(owner), json={"title": "t"})
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _patch(
    c: AsyncClient, h: dict[str, str], task: dict[str, Any], title: str
) -> httpx.Response:
    reader = {k: v for k, v in h.items() if k != WORKER_HEADER}
    version = (await c.get(f"/tasks/{task['id']}", headers=reader)).json()["version"]
    return await c.patch(
        f"/tasks/{task['id']}", headers=h, json={"expected_version": version, "title": title}
    )


async def test_an_agent_token_writes_a_task_only_as_a_worker() -> None:
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner = await _owner(c)
        agent = await _agent(c, owner)
        task = await _task(c, owner)
        worker = await _open_worker(c, agent)

        refused = await _patch(c, agent, task, "no worker")
        assert refused.status_code == 403, refused.text
        assert refused.json()["code"] == "task.write.needs_worker"

        ok = await _patch(c, _h(agent, **{WORKER_HEADER: worker}), task, "as worker")
        assert ok.status_code == 200, ok.text

        # The person from the web is not asked for one.
        assert (await _patch(c, _h(owner), task, "the person's")).status_code == 200

    async with tenant_session(owner["X-Workspace-Id"], str(uuid.uuid4())) as s:
        rows = (
            await s.execute(
                select(EntityRevision.worker_id, EntityRevision.snapshot).where(
                    EntityRevision.entity_id == uuid.UUID(task["id"])
                )
            )
        ).all()
    by_title = {r.snapshot.get("title"): r.worker_id for r in rows}
    assert by_title["as worker"] == uuid.UUID(worker)
    assert by_title["the person's"] is None


async def test_a_closed_or_malformed_worker_header_is_refused() -> None:
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner = await _owner(c)
        agent = await _agent(c, owner)
        task = await _task(c, owner)
        worker = await _open_worker(c, agent)
        closed = await c.post(f"/tasks/workers/{worker}/close", headers=agent)
        assert closed.status_code == 200, closed.text
        for value in (worker, "not-a-worker"):
            r = await _patch(c, _h(agent, **{WORKER_HEADER: value}), task, "x")
            assert r.status_code == 404, r.text
            assert r.json()["code"] == "worker.not_found"


async def test_one_call_is_one_worker() -> None:
    """A possession verb naming one worker in its body and another in the
    header would record the lease under one and the writes under the other."""
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner = await _owner(c)
        agent = await _agent(c, owner)
        task = await _task(c, owner)
        w1 = await _open_worker(c, agent)
        w2 = await _open_worker(c, agent)
        r = await c.post(
            f"/tasks/{task['id']}/leases",
            headers=_h(agent, **{WORKER_HEADER: w1}),
            json={"worker_id": w2},
        )
        assert r.status_code == 422, r.text
        assert r.json()["code"] == "worker.mismatch"
        same = await c.post(
            f"/tasks/{task['id']}/leases",
            headers=_h(agent, **{WORKER_HEADER: w1}),
            json={"worker_id": w1},
        )
        assert same.status_code == 200, same.text


def test_the_cli_names_its_worker_on_writes_only() -> None:
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.headers.get(WORKER_HEADER)))
        return httpx.Response(200, json={})

    with Client(base_url="http://t", transport=httpx.MockTransport(handler)) as c:
        c.worker = "11111111-1111-1111-1111-111111111111"
        c.get("/tasks")
        c.post("/tasks", json={})
        c.patch("/tasks/x", json={})
        c.delete("/tasks/x")
    assert seen == [
        ("GET", None),
        ("POST", "11111111-1111-1111-1111-111111111111"),
        ("PATCH", "11111111-1111-1111-1111-111111111111"),
        ("DELETE", "11111111-1111-1111-1111-111111111111"),
    ]


async def test_a_capability_writes_as_the_worker_that_minted_it() -> None:
    """The shell holding the URL is not a session; the minting call was.
    Before migration 0079 the capability carried no worker, so its write
    named none (and, with the refusal, would have been refused)."""
    from tests_helpers import as_agent

    from mycelium_mcp.gateway import execute_tool

    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner = await _owner(c)
        agent = await _agent(c, owner)
        task = await _task(c, owner)
        worker = await _open_worker(c, agent)
        raw_agent = agent["Authorization"].removeprefix("Bearer ")

        async def mint(worker_id: str) -> str:
            args = {
                "kind": "task_description",
                "resource_id": task["id"],
                "expected_version": 1,
                "worker_id": worker_id,
            }
            async with as_agent(raw_agent):
                out = await execute_tool("set_text_block_capability", args)
            assert "error" not in out, out
            return str(out["headers"]["Authorization"])

        version = (await c.get(f"/tasks/{task['id']}", headers=_h(owner))).json()["version"]
        without = await c.put(
            f"/tasks/{task['id']}/description/stream?expected_version={version}",
            headers={"Authorization": await mint(""), "Content-Type": "text/markdown"},
            content=b"nobody's",
        )
        assert without.status_code == 403, without.text
        assert without.json()["code"] == "task.write.needs_worker"

        written = await c.put(
            f"/tasks/{task['id']}/description/stream?expected_version={version}",
            headers={"Authorization": await mint(worker), "Content-Type": "text/markdown"},
            content=b"the worker's",
        )
        assert written.status_code == 200, written.text

    async with tenant_session(owner["X-Workspace-Id"], str(uuid.uuid4())) as s:
        rows = (
            await s.execute(
                select(EntityRevision.worker_id, EntityRevision.snapshot).where(
                    EntityRevision.entity_id == uuid.UUID(task["id"])
                )
            )
        ).all()
    assert {r.snapshot.get("description"): r.worker_id for r in rows}["the worker's"] == (
        uuid.UUID(worker)
    )


async def test_the_browser_extension_writes_as_the_worker_it_opened() -> None:
    """What the browser extension does since 2.6.5 (extension/src/bg/api.ts):
    its credential, the device ceremony's, an assistant's account-bound agent
    token, opens a worker per workspace and names it on every write. A
    capture and an edit go through, in each workspace the credential reaches,
    stamped with that workspace's worker; the worker of one workspace is not
    found in another, which is why one worker minted by the ceremony would
    not do; and a closed worker answers ``worker.not_found``, the answer the
    extension reopens on, with nothing written."""
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        person = await _owner(c)
        opened = (await c.post("/auth/device/authorize", json={"client": "extension"})).json()
        approved = await c.post(
            "/auth/device/approve", headers=person, json={"user_code": opened["user_code"]}
        )
        assert approved.status_code == 204, approved.text
        secret = (
            await c.post("/auth/device/token", json={"device_code": opened["device_code"]})
        ).json()["secret"]
        second = await c.post(
            "/workspaces", headers={"Authorization": person["Authorization"]}, json={"name": "B"}
        )
        assert second.status_code == 200, second.text
        workspaces = [person["X-Workspace-Id"], second.json()["id"]]
        workers: list[str] = []
        for ws in workspaces:
            panel = {"Authorization": f"Bearer {secret}", "X-Workspace-Id": ws}
            w = await c.post("/tasks/workers", headers=panel, json={"label": "browser extension"})
            assert w.status_code == 200, w.text
            workers.append(w.json()["id"])
            as_panel = _h(panel, **{WORKER_HEADER: workers[-1]})
            captured = await c.post("/tasks", headers=as_panel, json={"title": "from a page"})
            assert captured.status_code == 200, captured.text
            task = captured.json()
            edited = await c.patch(
                f"/tasks/{task['id']}",
                headers=as_panel,
                json={"expected_version": task["version"], "title": "renamed in the panel"},
            )
            assert edited.status_code == 200, edited.text
            async with tenant_session(ws, str(uuid.uuid4())) as s:
                stamped = set(
                    (
                        await s.execute(
                            select(EntityRevision.worker_id).where(
                                EntityRevision.entity_id == uuid.UUID(task["id"])
                            )
                        )
                    ).scalars()
                )
            assert stamped == {uuid.UUID(workers[-1])}

        panel_b = {"Authorization": f"Bearer {secret}", "X-Workspace-Id": workspaces[1]}
        foreign = await c.post(
            "/tasks", headers=_h(panel_b, **{WORKER_HEADER: workers[0]}), json={"title": "x"}
        )
        assert foreign.status_code == 404 and foreign.json()["code"] == "worker.not_found"

        closed = await c.post(f"/tasks/workers/{workers[1]}/close", headers=panel_b)
        assert closed.status_code == 200, closed.text
        refused = await c.post(
            "/tasks",
            headers=_h(panel_b, **{WORKER_HEADER: workers[1]}),
            json={"title": "after close"},
        )
        assert refused.status_code == 404 and refused.json()["code"] == "worker.not_found"
        titles = [t["title"] for t in (await c.get("/tasks", headers=panel_b)).json()]
        assert "after close" not in titles


async def test_an_old_browser_extension_is_told_to_update() -> None:
    """An extension older than 2.6.5 opens no worker, and puts the server's
    ``detail`` of a 403 in its alert as it comes (measured on the extension
    at 272363da). Its refusal keeps the code a client branches on and says,
    in the panel's language, to update the extension; an agent token that is
    not the extension's is still told how to open a worker."""
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        person = await _owner(c)
        opened = (await c.post("/auth/device/authorize", json={"client": "extension"})).json()
        approved = await c.post(
            "/auth/device/approve", headers=person, json={"user_code": opened["user_code"]}
        )
        assert approved.status_code == 204, approved.text
        secret = (
            await c.post("/auth/device/token", json={"device_code": opened["device_code"]})
        ).json()["secret"]
        old_panel = {
            "Authorization": f"Bearer {secret}",
            "X-Workspace-Id": person["X-Workspace-Id"],
        }
        agent = await _agent(c, person)
        answers: dict[tuple[str, str], dict[str, Any]] = {}
        for who, headers in (("extension", old_panel), ("agent", agent)):
            for language in ("en", "it"):
                r = await c.post(
                    "/tasks",
                    headers=_h(headers, **{"Accept-Language": language}),
                    json={"title": "from a page"},
                )
                assert r.status_code == 403, r.text
                answers[(who, language)] = r.json()
        titles = [t["title"] for t in (await c.get("/tasks", headers=person)).json()]
    assert "from a page" not in titles
    for (who, language), body in answers.items():
        assert body["code"] == "task.write.needs_worker", (who, language, body)
        wording = (
            MessageCode.TASK_WRITE_NEEDS_WORKER_EXTENSION
            if who == "extension"
            else MessageCode.TASK_WRITE_NEEDS_WORKER
        )
        assert body["detail"] == render(wording, language), (who, language, body)
    assert "update" in answers[("extension", "en")]["detail"]
    assert "aggiorna" in answers[("extension", "it")]["detail"]
