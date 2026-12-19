"""Independent verification of task 06283377 (docs/adr/0115), round 2, over
REST.

Attacks written by a verifier who did not write the feature, on 2.6 at
b44ec976. Each test states what it attacks. A red test is a defect; the
others pin a boundary that held.
"""

from __future__ import annotations

import uuid
from typing import Any

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from tests_helpers import rest_handoff

from mycelium_api.main import app
from mycelium_cli.http import WORKER_HEADER
from mycelium_core.db import tenant_session
from mycelium_core.models.entity_revision import EntityRevision
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.taxonomy import create_project


async def _owner(c: AsyncClient) -> tuple[dict[str, str], str]:
    su = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "VERIFY-ATTRIB-R2",
            },
        )
    ).json()
    return (
        {
            "Authorization": f"Bearer {su['token']}",
            "X-Workspace-Id": su["workspace_id"],
            "X-Workspace-Role": "owner",
        },
        str(su["user_id"]),
    )


async def _agent(c: AsyncClient, owner: dict[str, str]) -> dict[str, str]:
    r = await c.post("/agent-tokens", headers=owner, json={"name": "cli", "scope": "cli"})
    assert r.status_code in (200, 201), r.text
    return {"Authorization": f"Bearer {r.json()['raw']}", "X-Workspace-Id": owner["X-Workspace-Id"]}


async def _extension(c: AsyncClient, person: dict[str, str]) -> dict[str, str]:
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


async def _open_worker(c: AsyncClient, credential: dict[str, str]) -> str:
    r = await c.post("/tasks/workers", headers=credential, json={"label": "w"})
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


async def _station_project(org: str, user: str) -> tuple[str, dict[str, str]]:
    """A project whose workflow has a checking station; its id and states."""
    async with tenant_session(org, user) as s:
        w = await wf_svc.create_workflow(
            s,
            org_id=uuid.UUID(org),
            actor_id=uuid.UUID(user),
            name=f"stations-{uuid.uuid4().hex[:8]}",
            states=[
                wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
                wf_svc.StateSpec(name="working", ord=1),
                wf_svc.StateSpec(name="checking", ord=2, checks_work=True),
                wf_svc.StateSpec(name="closed", ord=3, is_terminal=True),
            ],
            transitions=[
                ("queued", "working"),
                ("working", "checking"),
                ("checking", "closed"),
                ("checking", "working"),
            ],
        )
        project = await create_project(
            s, org_id=uuid.UUID(org), actor_id=uuid.UUID(user), name=uuid.uuid4().hex[:8]
        )
        version = (
            await s.execute(
                select(ProjectProfile.version).where(ProjectProfile.tag_id == project.id)
            )
        ).scalar_one()
        await wf_svc.set_project_workflow(
            s,
            org_id=uuid.UUID(org),
            actor_id=uuid.UUID(user),
            project_tag_id=project.id,
            workflow_id=w.id,
            expected_version=version,
        )
        rows = (
            await s.execute(
                select(WorkflowState.name, WorkflowState.id).where(
                    WorkflowState.workflow_id == w.id
                )
            )
        ).all()
        states = {r.name: str(r.id) for r in rows}
    return str(project.id), states


async def _version(c: AsyncClient, headers: dict[str, str], task_id: str) -> int:
    return int((await c.get(f"/tasks/{task_id}", headers=headers)).json()["version"])


async def _moves(org: str, task_id: str) -> list[Any]:
    async with tenant_session(org, str(uuid.uuid4())) as s:
        return list(
            (
                await s.execute(
                    text(
                        "SELECT kind, worker_id, mover_class FROM task_moves "
                        "WHERE task_id = :t ORDER BY moved_at, id"
                    ),
                    {"t": task_id},
                )
            ).all()
        )


async def test_a_close_that_names_its_worker_only_in_the_header_is_accepted() -> None:
    """Defect 2 of round 1, the part that was read from the code and not
    run: a checker naming its worker only in X-Mycelium-Worker was refused
    the close as missing the lease. Run here over the real REST door: two
    workers of one credential, the author hands in, the other closes, and
    no call carries ``worker_id`` in its body. Every model move on record
    names the worker of its call."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, user = await _owner(c)
        org = owner["X-Workspace-Id"]
        agent = await _agent(c, owner)
        project, states = await _station_project(org, user)
        created = await c.post(
            "/tasks", headers=owner, json={"title": "checked", "project_tag_id": project}
        )
        assert created.status_code == 200, created.text
        task_id = created.json()["id"]
        author, checker = await _open_worker(c, agent), await _open_worker(c, agent)
        as_author = {**agent, WORKER_HEADER: author}
        as_checker = {**agent, WORKER_HEADER: checker}

        r = await c.post(f"/tasks/{task_id}/leases", headers=as_author, json={"worker_id": author})
        assert r.status_code == 200, r.text
        for state in ("working", "checking"):
            if state == "checking":
                r = await c.post(
                    f"/tasks/{task_id}/leases", headers=as_author, json={"worker_id": author}
                )
                assert r.status_code == 200, r.text
                await rest_handoff(c, agent, task_id, author)
            r = await c.post(
                f"/tasks/{task_id}/state",
                headers=as_author,
                json={
                    "expected_version": await _version(c, owner, task_id),
                    "state_id": states[state],
                },
            )
            assert r.status_code == 200, (state, r.text)
        r = await c.post(
            f"/tasks/{task_id}/leases", headers=as_checker, json={"worker_id": checker}
        )
        assert r.status_code == 200, r.text
        closed = await c.post(
            f"/tasks/{task_id}/state",
            headers=as_checker,
            json={
                "expected_version": await _version(c, owner, task_id),
                "state_id": states["closed"],
                # The one judgment of the task's prose contract (docs/adr/0124).
                "report": {"assertions": [{"number": 1, "outcome": "pass"}]},
            },
        )
        assert closed.status_code == 200, closed.text
    moves = await _moves(org, task_id)
    model_moves = [m for m in moves if m.mover_class != "person"]
    assert model_moves, moves
    assert all(m.worker_id is not None for m in model_moves), moves
    assert {str(m.worker_id) for m in model_moves} == {author, checker}, moves


async def test_a_change_of_project_records_its_move_under_the_worker_of_the_call() -> None:
    """Defect 2 of round 1, a second door. ``tasks.realign_state`` (called
    by ``tag_assignment.set_structural`` when a task changes project) arms
    the record of the move with ``worker_id=None`` written in the call, not
    with ``agent_workers.call_worker``. The browser extension of 2.6.5 sends
    ``project_tag_id`` on PATCH /tasks/{id} with its worker in the header
    (extension/src/bg/tasks.ts), so a panel moving a task to a project with
    another workflow writes a revision stamped with its worker and a
    task_moves row with none: two sources for one fact, the round-1 defect.
    A model move with no worker makes every worker of its principal an
    author of the round (``authorship.round_author``).

    Observed on b44ec976: the realign move's worker_id is NULL while the
    task's revisions of the same call name the extension's worker."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, user = await _owner(c)
        org = owner["X-Workspace-Id"]
        project, _states = await _station_project(org, user)
        credential = await _extension(c, owner)
        worker = await _open_worker(c, credential)
        panel = {**credential, WORKER_HEADER: worker}
        captured = await c.post("/tasks", headers=panel, json={"title": "from a page"})
        assert captured.status_code == 200, captured.text
        task = captured.json()
        moved = await c.patch(
            f"/tasks/{task['id']}",
            headers=panel,
            json={"expected_version": task["version"], "project_tag_id": project},
        )
        assert moved.status_code == 200, moved.text
        assert moved.json()["state_id"] != task["state_id"], "no realign happened"
    async with tenant_session(org, str(uuid.uuid4())) as s:
        revised = set(
            (
                await s.execute(
                    select(EntityRevision.worker_id).where(
                        EntityRevision.entity_id == uuid.UUID(task["id"])
                    )
                )
            ).scalars()
        )
    moves = await _moves(org, task["id"])
    assert revised == {uuid.UUID(worker)}, revised
    assert moves, "the realign was not recorded"
    assert [m.worker_id for m in moves] == [uuid.UUID(worker)] * len(moves), moves


async def test_an_old_extension_is_told_to_update_on_every_edit_it_makes() -> None:
    """Decision c1dddc9b: the refusal an extension credential meets for
    naming no worker says to update the extension. The author's test pins it
    on POST /tasks only; the extension of 2.6.4 also edits a task with PATCH
    /tasks/{id} and POST /tasks/{id}/description/append
    (extension/src/bg/tasks.ts). Each, on a task the person created, is
    refused with 403 and the update sentence, and saves nothing.

    Measured on b44ec976 and left out of the assertions, as ADR-0115 and
    other tasks account for them: POST /tasks/{id}/state answers 409
    task.lease.required with the agent's sentence (task 0ce74183, since
    2.4.0); POST /tasks/{id}/attachments answers 200 with no worker (ADR-0115,
    "the refusal guards the rows of tasks and comments"), unreachable from
    the old panel since its capture fails first."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, _user = await _owner(c)
        old_panel = await _extension(c, owner)
        task = (await c.post("/tasks", headers=owner, json={"title": "t"})).json()
        answers: dict[str, Any] = {}
        answers["patch"] = await c.patch(
            f"/tasks/{task['id']}",
            headers=old_panel,
            json={"expected_version": task["version"], "title": "renamed"},
        )
        answers["append"] = await c.post(
            f"/tasks/{task['id']}/description/append",
            headers=old_panel,
            json={"text": "from a page", "dedupe_if_tail_matches": True},
        )
        after = (await c.get(f"/tasks/{task['id']}", headers=owner)).json()
    summary = {
        k: (r.status_code, r.json().get("code"), r.json().get("detail")) for k, r in answers.items()
    }
    assert after["version"] == task["version"], (after, summary)
    for k, (status, code, detail) in summary.items():
        assert status == 403, (k, summary)
        assert code == "task.write.needs_worker", (k, summary)
        assert "update the Mycelium extension" in str(detail), (k, summary)


async def test_the_new_extension_names_its_worker_on_each_write() -> None:
    """Decision c1dddc9b, the new build: every write the panel makes with
    its worker in the header is accepted and stamped with that worker:
    capture, PATCH, append, attachment. (The panel's /state is held by
    task 0ce74183, 409 task.lease.required, opened apart.)"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, _user = await _owner(c)
        org = owner["X-Workspace-Id"]
        credential = await _extension(c, owner)
        worker = await _open_worker(c, credential)
        panel = {**credential, WORKER_HEADER: worker}
        task = (await c.post("/tasks", headers=panel, json={"title": "from a page"})).json()
        r = await c.patch(
            f"/tasks/{task['id']}",
            headers=panel,
            json={"expected_version": task["version"], "title": "renamed"},
        )
        assert r.status_code == 200, r.text
        r = await c.post(
            f"/tasks/{task['id']}/description/append",
            headers=panel,
            json={"text": "more", "dedupe_if_tail_matches": True},
        )
        assert r.status_code == 200, r.text
        r = await c.post(
            f"/tasks/{task['id']}/attachments",
            headers=panel,
            files={"file": ("a.txt", b"hello", "text/plain")},
        )
        assert r.status_code == 200, r.text
    async with tenant_session(org, str(uuid.uuid4())) as s:
        rows = (
            await s.execute(
                text(
                    "SELECT action, worker_id FROM activity_log "
                    "WHERE entity_id = :t ORDER BY ts, id"
                ),
                {"t": task["id"]},
            )
        ).all()
    assert rows, "nothing logged"
    assert {r.worker_id for r in rows} == {uuid.UUID(worker)}, rows


async def test_a_person_on_the_web_still_writes_with_no_worker() -> None:
    """Regression from the fixes: the person's session writes with no
    worker on every door, including a move (set_state now asks
    ``call_worker``) and a comment, and none of it is stamped."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, _user = await _owner(c)
        org = owner["X-Workspace-Id"]
        task = (await c.post("/tasks", headers=owner, json={"title": "mine"})).json()
        assert "id" in task, task
        r = await c.patch(
            f"/tasks/{task['id']}",
            headers=owner,
            json={"expected_version": task["version"], "title": "still mine"},
        )
        assert r.status_code == 200, r.text
        states = (await c.get(f"/tasks/{task['id']}/states", headers=owner)).json()
        target = next(
            s
            for s in states
            if s["id"] != task["state_id"] and not s["is_terminal"] and not s["checks_work"]
        )
        r = await c.post(
            f"/tasks/{task['id']}/state",
            headers=owner,
            json={"expected_version": r.json()["version"], "state_id": target["id"]},
        )
        assert r.status_code == 200, r.text
        r = await c.post(f"/tasks/{task['id']}/comments", headers=owner, json={"body": "hi"})
        assert r.status_code == 200, r.text
    moves = await _moves(org, task["id"])
    assert moves and all(m.worker_id is None for m in moves), moves
