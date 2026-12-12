"""Verification on every surface (docs/adr/0102): the REST routes, the MCP
tools and the CLI's own transition code, each against the real app.

The rule lives in one place (``task_leases.assert_may_close`` and
``tasks.set_verifier``); what is asserted here is that each door carries
what the rule needs (the worker, what a close names, the verifier) and
returns the rule's own refusal codes, so a surface that dropped a field
would fail here rather than silently close or silently refuse.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from tests_helpers import as_agent, stdio_agent

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.http import CLIError
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.services import agent_tokens as tokens_svc
from mycelium_core.services.auth import signup


class _Bridge(httpx.BaseTransport):
    """The CLI's synchronous client, served by the app on the test's loop
    (the same bridge as ``test_cli_token_protocol``)."""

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
                "workspace_name": "VERIFY",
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
    """The person gives the Default workflow the shape of the one in use:
    a station, and closing states that ask for more than the check. Written
    and read back over REST, so ``close_evidence`` crosses that surface."""
    wf = next(w for w in (await c.get("/workflows", headers=owner)).json() if w["is_default"])
    states = (await c.get(f"/workflows/{wf['id']}/states", headers=owner)).json()
    edits = [{k: s[k] for k in ("id", "name", "ord", "is_initial", "is_terminal")} for s in states]
    edits += [
        {"name": "verify", "ord": 10, "checks_work": True},
        {"name": "duplicated", "ord": 11, "is_terminal": True, "close_evidence": "duplicate_of"},
        {"name": "wontfix", "ord": 12, "is_terminal": True, "close_evidence": "person_decision"},
    ]
    pairs = [
        ("todo", "in_progress"),
        ("in_progress", "verify"),
        ("verify", "done"),
        ("verify", "duplicated"),
        ("verify", "wontfix"),
        ("verify", "todo"),
        ("done", "todo"),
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


async def _task(c: AsyncClient, h: dict[str, str]) -> dict[str, Any]:
    r = await c.post("/tasks", headers=h, json={"title": "t"})
    assert r.status_code == 200, r.text
    return r.json()


async def _to(
    c: AsyncClient, h: dict[str, str], tid: str, state_id: str, **extra: Any
) -> httpx.Response:
    version = (await c.get(f"/tasks/{tid}", headers=h)).json()["version"]
    return await c.post(
        f"/tasks/{tid}/state",
        headers=h,
        json={"state_id": state_id, "expected_version": version, **extra},
    )


async def test_rest_carries_the_evidence_the_verifier_and_the_close_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _station_workflow(c, owner)
        assert states["duplicated"]["close_evidence"] == "duplicate_of"
        assert states["wontfix"]["close_evidence"] == "person_decision"
        assert states["done"]["close_evidence"] == "check"
        cli = await _cli_token(c, owner)
        tid, original = (await _task(c, owner))["id"], (await _task(c, owner))["id"]
        # The person moves it into the station: no worker handed it over.
        for name in ("in_progress", "verify"):
            r = await _to(c, owner, tid, states[name]["id"])
            assert r.status_code == 200, r.text

        # The person names themselves as verifier; the read model says so.
        version = (await c.get(f"/tasks/{tid}", headers=owner)).json()["version"]
        me = (await c.get(f"/tasks/{tid}", headers=owner)).json()["assignee_handle"]
        r = await c.post(
            "/tasks/verifier",
            headers=owner,
            json={"task_id": tid, "expected_version": version, "verifier_handle": me},
        )
        assert r.status_code == 200, r.text
        assert r.json()["verifier_kind"] == "user"
        read = (await c.get(f"/tasks/{tid}", headers=owner)).json()
        assert (read["verifier_handle"], read["verifier_kind"]) == (me, "user")
        listed = (await c.get("/tasks", headers=owner, params={"ids": tid})).json()
        assert listed[0]["verifier_kind"] == "user"

        worker = (await c.post("/tasks/workers", headers=cli, json={"label": "c"})).json()["id"]
        r = await c.post(f"/tasks/{tid}/leases", headers=cli, json={"worker_id": worker})
        assert r.status_code == 200, r.text
        r = await _to(c, cli, tid, states["done"]["id"], worker_id=worker)
        assert r.status_code == 409, r.text
        assert r.json()["code"] == "task.close_verifier_is_person"

        # The CLI's token is a model's: it may not remove the person.
        version = (await c.get(f"/tasks/{tid}", headers=owner)).json()["version"]
        r = await c.post(
            "/tasks/verifier", headers=cli, json={"task_id": tid, "expected_version": version}
        )
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "task.verifier_person_only"
        r = await c.post(
            "/tasks/verifier", headers=owner, json={"task_id": tid, "expected_version": version}
        )
        assert r.status_code == 200 and r.json()["verifier_id"] is None

        # Duplicated over REST: refused without the original, closed with it.
        r = await c.post(f"/tasks/{tid}/leases", headers=cli, json={"worker_id": worker})
        assert r.status_code == 200, r.text
        r = await _to(c, cli, tid, states["duplicated"]["id"], worker_id=worker)
        assert r.status_code == 409 and "duplicate_of" in r.text, r.text
        r = await _to(
            c, cli, tid, states["duplicated"]["id"], worker_id=worker, duplicate_of=original
        )
        assert r.status_code == 200, r.text

        # And the CLI's own transition code sends it: reopen, and close the
        # second round as a duplicate through ``mycelium task to``.
        r = await _to(c, owner, tid, states["todo"]["id"])
        assert r.status_code == 200, r.text
        for name in ("in_progress", "verify"):
            r = await _to(c, owner, tid, states[name]["id"])
            assert r.status_code == 200, r.text
        loop = asyncio.get_running_loop()

        @contextlib.contextmanager
        def _client(*_a: Any, **_k: Any):
            with httpx.Client(transport=_Bridge(loop, c), base_url="http://t", headers=cli) as sc:
                yield sc

        monkeypatch.setattr(tasks_cmd, "client", _client)

        def move(**extra: Any) -> str:
            try:
                tasks_cmd._transition(tid, target_name="wontfix", worker=worker, **extra)
            except CLIError as exc:
                return str(exc)
            return "ok"

        assert "person_decision" in await asyncio.to_thread(move)
        # A comment is not a decision (docs/adr/0102): the person records one.
        r = await c.post(f"/tasks/{tid}/comments", headers=owner, json={"body": "drop it"})
        assert r.status_code in (200, 201), r.text
        assert "decision_not_found" in await asyncio.to_thread(move, decision=r.json()["id"])
        r = await c.post(
            "/tasks/decisions",
            headers=owner,
            json={"kind": "wontfix", "task_ids": [tid], "reason": "drop it"},
        )
        assert r.status_code in (200, 201), r.text
        assert await asyncio.to_thread(move, decision=r.json()["id"]) == "ok"


async def test_mcp_carries_the_verifier_and_the_evidence() -> None:
    from mycelium_mcp import tools_tasks
    from mycelium_mcp.server import (
        get_task,
        set_task_state,
        task_lease_acquire,
        worker_open,
    )

    async with admin_session() as s:
        su = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="MCP VERIFY",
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
        tid, original = (await _task(c, owner))["id"], (await _task(c, owner))["id"]
        for name in ("in_progress", "verify"):
            r = await _to(c, owner, tid, states[name]["id"])
            assert r.status_code == 200, r.text
    async with tenant_session(org, str(su.user_id)) as s:
        raw = (await tokens_svc.mint(s, org_id=su.org_id, actor_id=su.user_id, name="a")).raw

    # Naming a person verifier is open to a model too: over stdio (a model
    # with an agent token of the person's) the person names themselves.
    await stdio_agent(su.token, org)
    task = await get_task(token=su.token, org_id=org, task_id=tid)
    named = await tools_tasks.TOOLS["set_task_verifier"](
        token=su.token,
        org_id=org,
        task_id=tid,
        expected_version=task["version"],
        verifier_handle=task["assignee_handle"],
    )
    assert named["verifier_kind"] == "user"
    task = await get_task(token=su.token, org_id=org, task_id=tid)
    assert task["verifier_kind"] == "user"

    async with as_agent(raw):
        worker = (await worker_open(token="", org_id=""))["worker_id"]
        await task_lease_acquire(token="", org_id="", task_id=tid, worker_id=worker)
        refused = await _call(
            set_task_state,
            token="",
            org_id="",
            task_id=tid,
            expected_version=task["version"],
            state_id=states["duplicated"]["id"],
            worker_id=worker,
            duplicate_of=original,
        )
        assert refused == "task.close_verifier_is_person"
        refused = await _call(
            tools_tasks.TOOLS["set_task_verifier"],
            token="",
            org_id="",
            task_id=tid,
            expected_version=task["version"],
        )
        assert refused == "task.verifier_person_only"

    task = await get_task(token=su.token, org_id=org, task_id=tid)
    # stdio is a model holding the person's session (task 6568cd4d), so it is
    # refused the removal too; the person removes themselves in the app.
    refused = await _call(
        tools_tasks.TOOLS["set_task_verifier"],
        token=su.token,
        org_id=org,
        task_id=tid,
        expected_version=task["version"],
    )
    assert refused == "task.verifier_person_only"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post(
            "/tasks/verifier",
            headers=owner,
            json={"task_id": tid, "expected_version": task["version"]},
        )
        assert r.status_code == 200 and r.json()["verifier_id"] is None, r.text
    task = await get_task(token=su.token, org_id=org, task_id=tid)
    async with as_agent(raw):
        await task_lease_acquire(token="", org_id="", task_id=tid, worker_id=worker)
        done = await set_task_state(
            token="",
            org_id="",
            task_id=tid,
            expected_version=task["version"],
            state_id=states["duplicated"]["id"],
            worker_id=worker,
            duplicate_of=original,
        )
    assert done["task_id"] == tid


async def _call(fn: Any, **kwargs: Any) -> str:
    """A tool's refusal code, whichever way the tool reports it: a raised
    domain error, or the ``{"error": {"code": ...}}`` envelope."""
    from mycelium_core.errors import DomainError

    try:
        got = await fn(**kwargs)
    except DomainError as exc:
        return exc.code.value
    error = got.get("error") if isinstance(got, dict) else None
    assert error is not None, got
    return str(error["code"])
