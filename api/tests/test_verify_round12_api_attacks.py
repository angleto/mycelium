"""Twelfth adversarial verification of tasks b871a510, f17b0650 and 17559804,
over HTTP.

Written by a verifier that is not an author of the change and ran none of the
eleven earlier verifications. A test that passes is an attack that found
nothing.

The eleventh correction made ``task_leases.state_id`` and
``holder_user_id`` SET NULL: a lease whose state or user is deleted stays on
record, as spend and as a take (ADR-0104, "a lease with no state or user is
spend all the same"). Every reader of a lease must then hold with them
empty.
"""

from __future__ import annotations

import uuid

from httpx import AsyncClient
from tests_helpers import StepUpTransport

from mycelium_api.main import app


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def _signup(c: AsyncClient) -> dict[str, str]:
    a = (await c.post("/auth/signup", json={"email": _email(), "password": "pw-strong-123"})).json()
    return {"Authorization": f"Bearer {a['token']}", "X-Workspace-Id": a["workspace_id"]}


async def _states(c: AsyncClient, h: dict[str, str], task_id: str) -> dict[str, str]:
    rows = (await c.get(f"/tasks/{task_id}/states", headers=h)).json()
    return {r["name"]: r["id"] for r in rows}


async def _move(c: AsyncClient, h: dict[str, str], task: dict, state_id: str, **extra: str) -> dict:
    r = await c.post(
        f"/tasks/{task['id']}/state",
        headers=h,
        json={"state_id": state_id, "expected_version": task["version"], **extra},
    )
    assert r.status_code == 200, r.text
    return r.json()


async def test_the_board_reads_a_handoff_taken_in_a_state_the_workflow_dropped() -> None:
    """ADR-0104 (eleventh correction): deleting a state no task is in, which a
    person's edit of the workflow does, leaves the possessions taken in it on
    record with no state. The board reads them: ``GET
    /tasks/leases/last-handoff`` (every handoff of the workspace) and ``GET
    /tasks/{id}/leases?include_released=true`` (the task's history).
    ``LeaseOut.state_id`` is a required uuid."""
    transport = StepUpTransport(app)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        h = await _signup(c)
        task = (await c.post("/tasks", headers=h, json={"title": "passed on"})).json()
        states = await _states(c, h, task["id"])
        worker = (await c.post("/tasks/workers", headers=h, json={"label": "w-r12"})).json()

        task = await _move(c, h, task, states["in_progress"])
        r = await c.post(f"/tasks/{task['id']}/leases", headers=h, json={"worker_id": worker["id"]})
        assert r.status_code == 200, r.text
        # Handed back with the worker: the lease taken in "in_progress" is
        # released with reason handoff.
        task = await _move(c, h, task, states["todo"], worker_id=worker["id"])

        # The person renames "in_progress" to "doing" by importing the
        # workflow's own document: states are matched by name, so
        # "in_progress", which no task is in now, is deleted.
        wf_id = (await c.get(f"/tasks/{task['id']}/workflow", headers=h)).json().get("id")
        if wf_id is None:
            wfs = (await c.get("/workflows", headers=h)).json()
            wf_id = next(w["id"] for w in wfs if w["is_default"])
        doc = (await c.get(f"/workflows/{wf_id}/export", headers=h)).json()
        for st in doc["states"]:
            if st["name"] == "in_progress":
                st["name"] = "doing"
        for t in doc["transitions"]:
            for k in ("from_state", "to_state"):
                if t[k] == "in_progress":
                    t[k] = "doing"
        r = await c.post(
            f"/workflows/{wf_id}/import", headers={**h, "X-Workspace-Role": "owner"}, json=doc
        )
        assert r.status_code == 204, r.text

        handed = await c.get("/tasks/leases/last-handoff", headers=h)
        assert handed.status_code == 200, handed.text
        history = await c.get(f"/tasks/{task['id']}/leases?include_released=true", headers=h)
        assert history.status_code == 200, history.text
