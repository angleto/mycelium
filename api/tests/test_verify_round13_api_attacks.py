"""Thirteenth adversarial verification of tasks b871a510, f17b0650 and
17559804 (verifier's attacks, not the implementer's).

The twelfth correction's test empties the keys of the evidence as the owner
with the triggers off (``session_replication_role = replica``) and reads
fifteen surfaces. These attacks empty them the way production does, by the
deletes the surfaces admit (a person's edit of the workflow deleting a
state, a person deleting an assistant whose identity is named by the
evidence), with every trigger on, and then read the surfaces that test did
not: the task itself, the board, the digest, the escape rates, the handoffs,
and the CLI's ``show``, ``list`` and ``escapes``; then keep working the task.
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
from test_escalation_surfaces import ASKED  # type: ignore[import-not-found]
from test_verification_record_surfaces import (  # type: ignore[import-not-found]
    _Bridge,
    _owner,
    _task,
    _to,
)
from tests_helpers import as_agent, rest_handoff
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd


async def _workflow(c: AsyncClient, owner: dict[str, str], *, with_verify: bool) -> dict[str, Any]:
    wf = next(w for w in (await c.get("/workflows", headers=owner)).json() if w["is_default"])
    states = (await c.get(f"/workflows/{wf['id']}/states", headers=owner)).json()
    keep = [s for s in states if s["name"] != "verify"]
    edits = [{k: s[k] for k in ("id", "name", "ord", "is_initial", "is_terminal")} for s in keep]
    pairs = [("todo", "in_progress"), ("in_progress", "done"), ("done", "todo")]
    if with_verify:
        edits += [{"name": "verify", "ord": 10, "checks_work": True}]
        pairs += [("in_progress", "verify"), ("verify", "done"), ("verify", "todo")]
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


async def test_evidence_emptied_by_real_deletes_reads_on_every_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _workflow(c, owner, with_verify=True)
        created = (
            await c.post(
                "/ai-assistants",
                headers=owner,
                json={
                    "label": "Ext",
                    "handle": f"e{uuid.uuid4().hex[:8]}",
                    "scope": ["tasks:read", "tasks:write", "tasks:state"],
                },
            )
        ).json()
        assert "raw_secret" in created, created
        agent = {
            "Authorization": f"Bearer {created['raw_secret']}",
            "X-Workspace-Id": owner["X-Workspace-Id"],
        }
        tid = await _task(c, owner)
        author = (await c.post("/tasks/workers", headers=agent, json={"label": "a"})).json()["id"]
        checker = (await c.post("/tasks/workers", headers=agent, json={"label": "c"})).json()["id"]
        assert (await _to(c, owner, tid, states["in_progress"]["id"])).status_code == 200
        r = await c.post(f"/tasks/{tid}/leases", headers=agent, json={"worker_id": author})
        assert r.status_code == 200, r.text
        await rest_handoff(c, agent, tid, author)
        r = await _to(c, agent, tid, states["verify"]["id"], worker_id=author)
        assert r.status_code == 200, r.text
        r = await c.post(f"/tasks/{tid}/leases", headers=agent, json={"worker_id": checker})
        assert r.status_code == 200, r.text
        r = await _to(
            c, agent, tid, states["todo"]["id"], worker_id=checker, report={"cause": "gate"}
        )
        assert r.status_code == 200, r.text
        r = await c.post(
            "/tasks/escalate",
            headers=agent,
            json={"task_id": tid, "reason": "spec", "request": ASKED, "worker_id": checker},
        )
        assert r.status_code in (200, 201), r.text

        # Production's deletes, every trigger on: the person removes the
        # station from the workflow (the task is in todo) and deletes the
        # assistant whose identity the evidence names.
        states = await _workflow(c, owner, with_verify=False)
        r = await c.delete(f"/ai-assistants/{created['assistant']['id']}", headers=owner)
        assert r.status_code == 204, r.text

        reads = {
            "task": (f"/tasks/{tid}", {}),
            "board": ("/tasks", {}),
            "handoffs": (f"/tasks/{tid}/handoffs", {}),
            "escape-rates": ("/tasks/escape-rates", {}),
            "digest": (
                "/tasks/digest",
                {"start_from": "2026-11-01T00:00:00Z", "start_to": "2026-12-31T00:00:00Z"},
            ),
            "leases": ("/tasks/leases", {"include_released": "true"}),
            "last-handoff": ("/tasks/leases/last-handoff", {}),
            "task leases": (f"/tasks/{tid}/leases", {"include_released": "true"}),
            "checks": ("/tasks/checks", {"task_id": tid}),
            "escalations": ("/tasks/escalations", {"task_id": tid}),
            "waiting": ("/tasks/waiting-for-person", {}),
            # The escalation's request names the deleted assistant as its asker.
            "decisions": ("/decisions", {}),
        }
        failed = {}
        for name, (path, params) in reads.items():
            got = await c.get(path, headers=owner, params=params)
            if got.status_code != 200:
                failed[name] = (got.status_code, got.text[:300])
        assert not failed, failed

        loop = asyncio.get_running_loop()

        @contextlib.contextmanager
        def _client(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
            with httpx.Client(transport=_Bridge(loop, c), base_url="http://t", headers=owner) as sc:
                yield sc

        monkeypatch.setattr(tasks_cmd, "client", _client)
        runner = CliRunner()
        for args in (["show", tid], ["list"], ["escapes"], ["checks", tid], ["escalation", tid]):
            shown = await asyncio.to_thread(runner.invoke, tasks_cmd.app, args)
            assert shown.exit_code == 0, (args, shown.output, shown.exception)
            assert "None" not in shown.stdout, (args, shown.stdout)

        # The person keeps working the task after the deletes.
        # Answering the escalation's request resolves it (migration 0097).
        st = (await c.get("/tasks/escalations", headers=owner, params={"task_id": tid})).json()
        assert st["escalations"], st
        for esc in st["escalations"]:
            r = await c.post(
                "/decisions/answer",
                headers=owner,
                json={
                    "decision_id": esc["question"]["decision_id"],
                    "digest": esc["question"]["digest"],
                    "other": "go",
                },
            )
            assert r.status_code == 200, r.text
        st = (await c.get("/tasks/escalations", headers=owner, params={"task_id": tid})).json()
        assert all(e["resolved_at"] is not None for e in st["escalations"]), st
        assert (await _to(c, owner, tid, states["in_progress"]["id"])).status_code == 200
        r = await _to(c, owner, tid, states["done"]["id"])
        assert r.status_code == 200, r.text


async def test_a_lease_reads_back_as_the_server_answered_it() -> None:
    """The birth trigger rewrites ``acquired_at``: what the server answered
    when the lease was taken must be what it reads back afterwards."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _workflow(c, owner, with_verify=True)
        tid = await _task(c, owner)
        assert (await _to(c, owner, tid, states["in_progress"]["id"])).status_code == 200
        r = await c.post("/agent-tokens", headers=owner, json={"name": "cli", "scope": "cli"})
        agent = {
            "Authorization": f"Bearer {r.json()['raw']}",
            "X-Workspace-Id": owner["X-Workspace-Id"],
        }
        w = (await c.post("/tasks/workers", headers=agent, json={"label": "a"})).json()["id"]
        r = await c.post(f"/tasks/{tid}/leases", headers=agent, json={"worker_id": w})
        assert r.status_code == 200, r.text
        taken = r.json()
        again = (
            await c.get(f"/tasks/{tid}/leases", headers=owner, params={"include_released": "true"})
        ).json()
        mine = next(x for x in again if x["id"] == taken["id"])
        assert mine["acquired_at"] == taken["acquired_at"], (taken, mine)
        assert mine["expires_at"] == taken["expires_at"], (taken, mine)


async def test_mcp_reads_evidence_after_real_deletes() -> None:
    from mycelium_mcp import tools_tasks
    from mycelium_mcp.server import task_leases_list

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _workflow(c, owner, with_verify=True)
        r = await c.post("/agent-tokens", headers=owner, json={"name": "cli", "scope": "cli"})
        raw = r.json()["raw"]
        agent = {"Authorization": f"Bearer {raw}", "X-Workspace-Id": owner["X-Workspace-Id"]}
        tid = await _task(c, owner)
        author = (await c.post("/tasks/workers", headers=agent, json={"label": "a"})).json()["id"]
        assert (await _to(c, owner, tid, states["in_progress"]["id"])).status_code == 200
        r = await c.post(f"/tasks/{tid}/leases", headers=agent, json={"worker_id": author})
        assert r.status_code == 200, r.text
        await rest_handoff(c, agent, tid, author)
        r = await _to(c, agent, tid, states["verify"]["id"], worker_id=author)
        assert r.status_code == 200, r.text
        r = await _to(c, owner, tid, states["todo"]["id"])
        assert r.status_code == 200, r.text
        await _workflow(c, owner, with_verify=False)
        async with as_agent(raw):
            listed = await task_leases_list(token="", org_id="", task_id=tid, include_released=True)
            rates = await tools_tasks.TOOLS["check_escape_rates"](token="", org_id="")
            checks = await tools_tasks.TOOLS["task_checks"](token="", org_id="", task_id=tid)
        assert listed["items"], listed
        assert all(v != "None" for x in listed["items"] for v in x.values()), listed
        assert "'None'" not in repr(checks), checks
        assert rates is not None
