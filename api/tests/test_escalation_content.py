"""While an escalation waits, an agent writes nothing on the task but comments
(task bbc79ac7, migration 0093), through the REST surface against the real app.

The hole this closes was measured on 2.6 in round 6 of task 6568cd4d: an
agent escalated with reason ``scope`` and then PATCHed the description of the
waiting task, and was answered 200.
"""

from __future__ import annotations

from typing import Any

from httpx import ASGITransport, AsyncClient
from test_escalation_surfaces import ASKED  # type: ignore[import-not-found]
from test_verification_record_surfaces import (  # type: ignore[import-not-found]
    _cli_token,
    _owner,
    _station_workflow,
    _task,
    _to,
)

from mycelium_api.main import app


async def test_an_agent_comments_on_a_waiting_task_and_edits_nothing_else() -> None:
    """With a ``scope`` escalation open, the agent that raised it, writing as
    its worker, is refused a PATCH of the description, an edit of the
    checklist and a generic tag, each 409 ``task.escalated``; its comment
    lands; once a person resolves the escalation its edits pass again. The
    person edits the waiting task with no second step (ADR-0112).

    theory/Escalate.sym, ``CONTENT_HELD_WHILE_WAITING``, ``COMMENT_WHILE_WAITING``
    and ``EDIT_AFTER_RESOLUTION``. Observed failing on 2026-12-14 at 656e93d7,
    before migration 0093: the description PATCH answered 200.
    """
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _station_workflow(c, owner)
        cli = await _cli_token(c, owner)
        worker = (await c.post("/tasks/workers", headers=cli, json={"label": "a"})).json()["id"]
        as_worker = {**cli, "X-Mycelium-Worker": worker}
        tid = await _task(c, owner)
        r = await c.post(f"/tasks/{tid}/checklist", headers=owner, json={"text": "export"})
        assert r.status_code == 201, r.text
        item = r.json()
        r = await c.post("/tags", headers=owner, json={"name": "later", "kind": "generic"})
        assert r.status_code in (200, 201), r.text
        tag = r.json()["id"]
        assert (await _to(c, owner, tid, states["in_progress"]["id"])).status_code == 200
        r = await c.post(f"/tasks/{tid}/leases", headers=cli, json={"worker_id": worker})
        assert r.is_success, r.text
        r = await c.post(
            "/tasks/escalate",
            headers=cli,
            json={
                "task_id": tid,
                "reason": "scope",
                "request": ASKED,
                "worker_id": worker,
            },
        )
        assert r.status_code == 200, r.text

        async def version() -> int:
            v: int = (await c.get(f"/tasks/{tid}", headers=owner)).json()["version"]
            return v

        refused: dict[str, Any] = {
            "description": await c.patch(
                f"/tasks/{tid}",
                headers=as_worker,
                json={"description": "only the import half", "expected_version": await version()},
            ),
            "checklist edit": await c.patch(
                f"/tasks/{tid}/checklist/{item['id']}",
                headers=as_worker,
                json={"expected_version": item["version"], "text": "nothing"},
            ),
            "checklist add": await c.post(
                f"/tasks/{tid}/checklist", headers=as_worker, json={"text": "more"}
            ),
            "tag": await c.post(f"/tasks/{tid}/tags", headers=as_worker, json={"tag_id": tag}),
        }
        for name, resp in refused.items():
            assert resp.status_code == 409, (name, resp.text)
            assert resp.json()["code"] == "task.escalated", name

        r = await c.post(f"/tasks/{tid}/comments", headers=as_worker, json={"body": "why: x"})
        assert r.status_code == 200, r.text

        r = await c.patch(
            f"/tasks/{tid}",
            headers=owner,
            json={"description": "the person narrows it", "expected_version": await version()},
        )
        assert r.status_code == 200, r.text

        st = (await c.get("/tasks/escalations", headers=owner, params={"task_id": tid})).json()
        question = st["escalations"][0]["question"]
        answer = {
            "decision_id": question["decision_id"],
            "digest": question["digest"],
            "other": "keep the import half",
        }
        r = await c.post("/decisions/answer", headers=owner, json=answer)
        assert r.status_code == 200, r.text
        r = await c.patch(
            f"/tasks/{tid}",
            headers=as_worker,
            json={"description": "the import half", "expected_version": await version()},
        )
        assert r.status_code == 200, r.text
        r = await c.post(f"/tasks/{tid}/tags", headers=as_worker, json={"tag_id": tag})
        assert r.is_success, r.text
