"""Fourth check of problem reports: the destination is checked again at every
filing, whatever role the reporter's request runs as.

Seen failing at 5433e479: both cases of the first test, and the ``guest`` case
of the other two."""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from test_user_reports_api import _configured, _h  # type: ignore[import-not-found]

from mycelium_api.main import app
from mycelium_core.db import admin_session, as_tenant, tenant_session
from mycelium_core.models.notification import Notification
from mycelium_core.models.task import Task
from mycelium_core.models.user_report import UserReport
from mycelium_core.services import memberships as mem_svc
from mycelium_core.services import user_reports as svc
from mycelium_core.services.auth import signup


async def _colleague(op: dict[str, str], project: uuid.UUID, role: str = "member") -> uuid.UUID:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    async with admin_session() as s:
        uid = (await signup(s, email=email, password="pw-strong-123", org_name="C")).user_id
    org, me = uuid.UUID(op["workspace_id"]), uuid.UUID(op["user_id"])
    async with tenant_session(str(org), str(me), actor_kind="human_api") as s:
        await mem_svc.add_member(s, org_id=org, actor_id=me, email=email, role=role)
    async with admin_session() as s:
        await svc.configure(
            s,
            report_mode=svc.ReportMode.here,
            org_id=org,
            project_tag_id=project,
            user_id=uid,
        )
    return uid


@pytest.mark.parametrize("change", ["left", "guest"])
async def test_filing_is_refused_once_the_configured_person_cannot_take_it(change: str) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        op, rep, project = await _configured(c)
        uid = await _colleague(op, project)
        org, me = uuid.UUID(op["workspace_id"]), uuid.UUID(op["user_id"])
        async with tenant_session(str(org), str(me), actor_kind="human_api") as s:
            if change == "left":
                await mem_svc.remove_member(s, org_id=org, actor_id=me, target_user_id=uid)
            else:
                await mem_svc.set_member_role(
                    s, org_id=org, actor_id=me, target_user_id=uid, role="guest"
                )
        r = await c.post(
            "/reports", headers=_h(rep["token"], rep["workspace_id"]), json={"body": "SECRET-TEXT"}
        )
        print(change, r.status_code, r.text[:300])
        async with tenant_session(str(org), str(me)) as s:
            owners = (
                (
                    await s.execute(
                        select(Task.owner_id).join(UserReport, UserReport.task_id == Task.id)
                    )
                )
                .scalars()
                .all()
            )
            told = (
                await s.execute(
                    select(Notification.user_id, Notification.title).where(
                        Notification.kind == "user_report_new"
                    )
                )
            ).all()
        print("task owned by them", uid in owners, "told", [(u == uid, t) for u, t in told])
        assert r.status_code == 409


@pytest.mark.parametrize("acts_as", ["guest", "member"])
async def test_the_reporters_own_role_does_not_decide_the_destination(acts_as: str) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        op, rep, _project = await _configured(c)
        h = {**_h(rep["token"], rep["workspace_id"]), "X-Workspace-Role": acts_as}
        r = await c.post("/reports", headers=h, json={"body": "from a guest"})
        print(acts_as, r.status_code, r.text[:300])
        assert r.status_code == 200
        _ = op


@pytest.mark.parametrize("acts_as", ["guest", "member"])
async def test_still_broken_reopens_whatever_role_the_reporter_acts_as(acts_as: str) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        op, rep, _project = await _configured(c)
        h = _h(rep["token"], rep["workspace_id"])
        rid = (await c.post("/reports", headers=h, json={"body": "x"})).json()["id"]
        async with tenant_session(op["workspace_id"], op["user_id"], actor_kind="human_api") as s:
            tid = (
                await s.execute(select(UserReport.task_id).where(UserReport.id == uuid.UUID(rid)))
            ).scalar_one()
            await s.execute(
                text(
                    "INSERT INTO workflow_transitions (org_id, workflow_id, from_state_id,"
                    " to_state_id) SELECT d.org_id, d.workflow_id, d.id, t.id"
                    " FROM workflow_states d JOIN workflow_states t"
                    " ON t.workflow_id = d.workflow_id AND t.name = 'todo'"
                    " WHERE d.org_id = :o AND d.name = 'done' ON CONFLICT DO NOTHING"
                ),
                {"o": op["workspace_id"]},
            )
            await s.execute(
                text(
                    "UPDATE tasks SET state_id = (SELECT id FROM workflow_states w"
                    " WHERE w.org_id = :o AND w.name = 'done' LIMIT 1) WHERE id = :t"
                ),
                {"o": op["workspace_id"], "t": tid},
            )
        r = await c.post(
            "/reports/reply",
            headers={**h, "X-Workspace-Role": acts_as},
            json={"report_id": rid, "body": "", "action": "still_broken"},
        )
        print(acts_as, r.status_code, r.json().get("phase"))
        assert r.json()["phase"] == "received"


async def test_what_a_request_says_of_itself_stays_in_its_workspace() -> None:
    """The role, the project, the worker and the fence of a request mean
    nothing in another workspace, and are back afterwards. Added by the
    author with the correction of ``as_tenant``."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        op, rep, _project = await _configured(c)
        async with tenant_session(rep["workspace_id"], rep["user_id"]) as s:
            names = ("current_role", "current_project", "current_worker", "lease_fence")
            for name in names:
                await s.execute(text(f"SELECT set_config('app.{name}', 'home', true)"))
            read = text("SELECT " + ", ".join(f"current_setting('app.{n}', true)" for n in names))
            async with as_tenant(s, org_id=op["workspace_id"], user_id=op["user_id"]):
                assert set((await s.execute(read)).one()) == {""}
            assert set((await s.execute(read)).one()) == {"home"}
