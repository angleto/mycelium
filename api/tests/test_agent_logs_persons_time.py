"""An agent logs a person's time with a permission of its own (docs/adr/0089).

The case that asked for it: a call recorded on a voice recorder, archived by
an agent that measured its start and length from the recording, and the
person asking that agent to log the call's time. Since ADR-0083 a manual
entry was a person's act and the agent was refused. Now an assistant granted
``time:log`` writes the entry, as the person's time and marked with who
wrote it; correcting and deleting an entry stay the person's.

Through the real app with real assistant tokens, because the permission is
enforced at the surface and the provenance is resolved there.
"""

from __future__ import annotations

import uuid
from typing import Any

from httpx import AsyncClient
from tests_helpers import StepUpTransport

from mycelium_api.main import app


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def _owner(c: AsyncClient) -> tuple[dict[str, str], str]:
    su = (
        await c.post(
            "/auth/signup",
            json={"email": _email(), "password": "pw-strong-123", "workspace_name": "LOG"},
        )
    ).json()
    headers = {
        "Authorization": f"Bearer {su['token']}",
        "X-Workspace-Id": su["workspace_id"],
        "X-Workspace-Role": "owner",
    }
    return headers, su["user_id"]


async def _assistant(
    c: AsyncClient, owner: dict[str, str], scope: list[str]
) -> tuple[dict[str, str], str]:
    created = (
        await c.post(
            "/ai-assistants",
            headers=owner,
            json={"label": "Recorder", "scope": scope},
        )
    ).json()
    assert "raw_secret" in created, created
    # The server mints the handle from the label; the entry names that one,
    # as the actor directory lists it.
    actors = (await c.get("/actors", headers=owner)).json()
    handle = next(a["handle"] for a in actors if a["ref_id"] == created["assistant"]["id"])
    return {
        "Authorization": f"Bearer {created['raw_secret']}",
        "X-Workspace-Id": owner["X-Workspace-Id"],
    }, handle


def _call(task_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "started_at": "2026-12-02T19:01:56+01:00",
        "duration_seconds": 979,
        "memo": "call measured from its recording",
        **extra,
    }


async def _task(c: AsyncClient, owner: dict[str, str]) -> str:
    r = await c.post("/tasks", headers=owner, json={"title": "maxirata"})
    assert r.status_code in (200, 201), r.text
    return str(r.json()["id"])


async def test_an_assistant_granted_time_log_logs_the_persons_time() -> None:
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner, user_id = await _owner(c)
        task = await _task(c, owner)
        agent, handle = await _assistant(c, owner, ["tasks:read", "time:read", "time:log"])

        r = await c.post("/time/entries", headers=agent, json=_call(task))
        assert r.status_code in (200, 201), r.text
        entry = r.json()
        # The person's time: billed to them, counted in their totals.
        assert entry["user_id"] == user_id
        assert entry["worker_id"] is None
        assert entry["duration_seconds"] == 979
        # And it says who wrote it, which is what makes it checkable later.
        assert entry["entered_by_handle"] == handle
        assert entry["entered_by_kind"] is not None

        listed = (await c.get("/time/entries", headers=owner)).json()
        mine = next(e for e in listed if e["id"] == entry["id"])
        assert mine["entered_by_handle"] == handle


async def test_a_persons_own_entry_carries_no_writer() -> None:
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner, _ = await _owner(c)
        task = await _task(c, owner)
        r = await c.post("/time/entries", headers=owner, json=_call(task))
        assert r.status_code in (200, 201), r.text
        assert r.json()["entered_by_handle"] is None
        assert r.json()["entered_by_kind"] is None


async def test_time_write_alone_does_not_log_the_persons_time() -> None:
    """Starting and stopping its own timer is not writing past intervals into
    the person's billable time: the second needs its own grant."""
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner, _ = await _owner(c)
        task = await _task(c, owner)
        agent, _ = await _assistant(c, owner, ["tasks:read", "time:read", "time:write"])
        r = await c.post("/time/entries", headers=agent, json=_call(task))
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "agent.scope_denied"


async def test_correcting_and_deleting_stay_the_persons() -> None:
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner, _ = await _owner(c)
        task = await _task(c, owner)
        agent, _ = await _assistant(c, owner, ["tasks:read", "time:read", "time:write", "time:log"])
        entry = (await c.post("/time/entries", headers=agent, json=_call(task))).json()

        r = await c.patch(
            f"/time/entries/{entry['id']}",
            headers=agent,
            json={"billable": False, "expected_version": entry["version"]},
        )
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "agent.person_only"
        r = await c.delete(f"/time/entries/{entry['id']}", headers=agent)
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "agent.person_only"

        # The person marks it not billable, the correction this design leaves
        # to them.
        r = await c.patch(
            f"/time/entries/{entry['id']}",
            headers=owner,
            json={"billable": False, "expected_version": entry["version"]},
        )
        assert r.status_code == 200, r.text
        after = (await c.get(f"/time/entries/{entry['id']}", headers=owner)).json()
        assert after["billable"] is False
        # The correction keeps who wrote the entry.
        assert after["entered_by_handle"] == entry["entered_by_handle"]
