"""Independent verification of task 06283377 (docs/adr/0115) over REST.

Attacks written by a verifier who did not write the feature, on 2.6 at
e67cb8cd. Each test states what it attacks. A red test is a defect; the
others pin a boundary that held.
"""

from __future__ import annotations

import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select, text
from tests_helpers import StepUpTransport

from mycelium_api.main import app
from mycelium_cli.http import WORKER_HEADER
from mycelium_core.db import tenant_session, with_actor
from mycelium_core.models.entity_revision import EntityRevision
from mycelium_core.services import agent_workers as workers_svc


async def _owner(c: AsyncClient) -> dict[str, str]:
    su = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "VERIFY-ATTRIB",
            },
        )
    ).json()
    return {
        "Authorization": f"Bearer {su['token']}",
        "X-Workspace-Id": su["workspace_id"],
        "X-Workspace-Role": "owner",
    }


async def _agent(c: AsyncClient, owner: dict[str, str]) -> dict[str, str]:
    r = await c.post("/agent-tokens", headers=owner, json={"name": "cli", "scope": "cli"})
    assert r.status_code in (200, 201), r.text
    return {"Authorization": f"Bearer {r.json()['raw']}", "X-Workspace-Id": owner["X-Workspace-Id"]}


async def _open_worker(c: AsyncClient, agent: dict[str, str]) -> str:
    r = await c.post("/tasks/workers", headers=agent, json={"label": "w"})
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


async def _task(c: AsyncClient, owner: dict[str, str]) -> dict[str, Any]:
    r = await c.post("/tasks", headers=owner, json={"title": "t"})
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _extension_credential(c: AsyncClient, person: dict[str, str]) -> dict[str, str]:
    """The credential the browser extension holds: the device ceremony's."""
    opened = (await c.post("/auth/device/authorize", json={"client": "extension"})).json()
    approved = await c.post(
        "/auth/device/approve", headers=person, json={"user_code": opened["user_code"]}
    )
    assert approved.status_code == 204, approved.text
    collected = await c.post("/auth/device/token", json={"device_code": opened["device_code"]})
    assert collected.status_code == 200, collected.text
    return {
        "Authorization": f"Bearer {collected.json()['secret']}",
        "X-Workspace-Id": person["X-Workspace-Id"],
    }


async def test_the_browser_extension_still_captures_and_edits_a_task() -> None:
    """Attack f, regression on a documented client. The extension
    (extension/src/bg/capture.ts, tasks.ts) holds the credential the device
    ceremony mints, an assistant's agent token: it captures a task with
    POST /tasks and edits one with PATCH /tasks/{id}. ADR-0115 named the CLI
    and "legacy integrations" as the clients the refusal reaches; the
    extension was not named, had no worker_open step, and with
    task_lease_required_for_agents on by default it could no longer capture
    a task.

    Observed on e67cb8cd: POST /tasks answers 403 task.write.needs_worker.

    Setup rewritten on 2026-12-11, assertions unchanged. The person decided
    that day (comment on task 06283377) that 2.6.5 may break an installed
    extension until it is updated, which replaces the condition of comment
    e08a4861 that this test pass as the extension of 2.6.4 calls. So the
    test plays the extension of 2.6.5 (extension/src/bg/api.ts): it opens a
    worker with its own credential and names it in X-Mycelium-Worker on
    every write. What an extension that does not is told is
    test_worker_header.test_an_old_browser_extension_is_told_to_update."""
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        person = await _owner(c)
        credential = await _extension_credential(c, person)
        opened = await c.post(
            "/tasks/workers", headers=credential, json={"label": "browser extension"}
        )
        panel = {**credential, WORKER_HEADER: str(opened.json()["id"])}
        captured = await c.post("/tasks", headers=panel, json={"title": "from a page"})
        assert captured.status_code == 200, captured.text
        task = captured.json()
        edited = await c.patch(
            f"/tasks/{task['id']}",
            headers=panel,
            json={"expected_version": task["version"], "title": "renamed in the panel"},
        )
        assert edited.status_code == 200, edited.text


async def test_a_move_records_the_worker_of_the_call() -> None:
    """Attack a ("from one point"): the record of a move (task_moves) takes
    its worker from a second setting, app.move_worker, which
    tasks.set_state fills from the body's worker_id and not from the call's
    worker. ADR-0115 point 4: "one call is one worker", and the header is
    the REST form of the call's worker. A REST caller that names its worker
    in the header only (as ADR-0115 tells it to) writes a revision stamped
    with the worker and a move record with none.

    Observed on e67cb8cd: the revision names the worker; of the task's two
    moves, the one the lease made names it and the one the header-only
    POST /tasks/{id}/state made has worker_id NULL."""
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner = await _owner(c)
        agent = await _agent(c, owner)
        task = await _task(c, owner)
        worker = await _open_worker(c, agent)
        as_worker = {**agent, WORKER_HEADER: worker}
        taken = await c.post(
            f"/tasks/{task['id']}/leases", headers=as_worker, json={"worker_id": worker}
        )
        assert taken.status_code == 200, taken.text
        states = (await c.get(f"/tasks/{task['id']}/states", headers=agent)).json()
        current = (await c.get(f"/tasks/{task['id']}", headers=agent)).json()
        target = next(
            s
            for s in states
            if s["id"] != current["state_id"] and not s["is_terminal"] and not s["checks_work"]
        )
        moved = await c.post(
            f"/tasks/{task['id']}/state",
            headers=as_worker,
            json={"expected_version": current["version"], "state_id": target["id"]},
        )
        assert moved.status_code == 200, moved.text

    async with tenant_session(owner["X-Workspace-Id"], str(uuid.uuid4())) as s:
        moves = (
            await s.execute(
                text("SELECT worker_id FROM task_moves WHERE task_id = :t ORDER BY moved_at"),
                {"t": task["id"]},
            )
        ).all()
        revised = (
            await s.execute(
                select(EntityRevision.worker_id).where(
                    EntityRevision.entity_id == uuid.UUID(task["id"]),
                    EntityRevision.worker_id.is_not(None),
                )
            )
        ).scalars()
    assert set(revised) == {uuid.UUID(worker)}
    # Every move of this task was made by the agent as ``worker``: the
    # lease's (taking it moved it) and the one named by the header only.
    assert [m.worker_id for m in moves] == [uuid.UUID(worker)] * len(moves), moves


async def test_a_minted_worker_is_nobodys_to_name_over_rest() -> None:
    """Attack c: a model reusing the worker the server minted for a run.
    The id is visible to every member (workers_list); naming it in the
    header must be refused as not found, so a model cannot write as a run."""
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner = await _owner(c)
        agent = await _agent(c, owner)
        task = await _task(c, owner)
    org = owner["X-Workspace-Id"]
    async with tenant_session(org, str(uuid.uuid4())) as s:
        user = (
            await s.execute(text("SELECT user_id FROM memberships WHERE org_id = :o"), {"o": org})
        ).scalar_one()
    async with tenant_session(org, str(user)) as s:
        async with with_actor(s, actor_kind="agent_run", actor_subject_id=str(uuid.uuid4())):
            hosted = await workers_svc.mint_hosted(
                s,
                org_id=uuid.UUID(org),
                actor_id=user,
                kind=workers_svc.HOSTED_RUN,
                key=str(uuid.uuid4()),
            )
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        version = (await c.get(f"/tasks/{task['id']}", headers=agent)).json()["version"]
        r = await c.patch(
            f"/tasks/{task['id']}",
            headers={**agent, WORKER_HEADER: str(hosted.id)},
            json={"expected_version": version, "title": "as the run"},
        )
    assert r.status_code == 404, r.text
    assert r.json()["code"] == "worker.not_found"
