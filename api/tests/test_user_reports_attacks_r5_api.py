"""Fifth check of problem reports: whose role decides, over REST, with real
memberships rather than a header standing in for one."""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from test_user_reports_api import _configured, _h, _signup  # type: ignore[import-not-found]

from mycelium_api.main import app
from mycelium_core.db import tenant_session
from mycelium_core.models.user_report import UserReport
from mycelium_core.services import memberships as mem_svc


async def _guest_reporter(c: AsyncClient, host: dict[str, str]) -> dict[str, str]:
    """A person whose only role in ``host``'s workspace is guest."""
    who = await _signup(c)
    me = (await c.get("/auth/me", headers=_h(who["token"], who["workspace_id"]))).json()
    async with tenant_session(host["workspace_id"], host["user_id"], actor_kind="human_api") as s:
        await mem_svc.add_member(
            s,
            org_id=uuid.UUID(host["workspace_id"]),
            actor_id=uuid.UUID(host["user_id"]),
            email=me["email"],
            role="guest",
        )
    return who


@pytest.mark.parametrize("where", ["another workspace", "the handling workspace"])
async def test_a_guest_files_and_is_answered(where: str) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        op, rep, _project = await _configured(c)
        host = rep if where == "another workspace" else op
        who = await _guest_reporter(c, host)
        gh = _h(who["token"], host["workspace_id"])
        oh = _h(op["token"], op["workspace_id"])
        r = await c.post("/reports", headers=gh, json={"body": "from a guest"})
        assert r.status_code == 200, r.text
        rid = r.json()["id"]
        async with tenant_session(op["workspace_id"], op["user_id"], actor_kind="human_api") as s:
            tid = str(
                (
                    await s.execute(
                        select(UserReport.task_id).where(UserReport.id == uuid.UUID(rid))
                    )
                ).scalar_one()
            )
        # A guest of the handling workspace, or an operator acting as one,
        # does not answer from the task.
        body = {"task_id": tid, "body": "looking", "asks_answer": True}
        for h in (gh, {**oh, "X-Workspace-Role": "guest"}):
            no = await c.post("/reports/answer", headers=h, json=body)
            assert no.status_code in (403, 404), no.text
        yes = await c.post("/reports/answer", headers=oh, json=body)
        assert yes.status_code == 200, yes.text
        back = await c.post("/reports/reply", headers=gh, json={"report_id": rid, "body": "yes"})
        assert back.status_code == 200, back.text
        # The window did not leave the guest more than they had.
        no = await c.post("/tasks", headers=gh, json={"title": "x"})
        assert no.status_code == 403, no.text


@pytest.mark.parametrize("change", ["left", "guest"])
async def test_the_administrators_role_does_not_make_a_person_fit(change: str) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        op, rep, project = await _configured(c)
        who = await _guest_reporter(c, op) if change == "guest" else rep
        from test_user_reports_api import _ADMIN_PW, _email

        from mycelium_core.bootstrap_admin import ensure_admin

        email = _email()
        await ensure_admin(email, _ADMIN_PW)
        login = await c.post("/auth/login", json={"email": email, "password": _ADMIN_PW})
        r = await c.put(
            "/admin/reports",
            headers={"Authorization": f"Bearer {login.json()['token']}", "X-Admin-Mode": "1"},
            json={
                "mode": "here",
                "org_id": op["workspace_id"],
                "project_tag_id": str(project),
                "user_id": who["user_id"],
            },
        )
        assert r.status_code == 422 or r.status_code == 400, r.text


async def test_a_reporter_who_left_home_does_not_block_the_operator() -> None:
    """The person told is not asked for a role where they are told."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        op, rep, _project = await _configured(c)
        who = await _guest_reporter(c, rep)
        gh = _h(who["token"], rep["workspace_id"])
        rid = (await c.post("/reports", headers=gh, json={"body": "x"})).json()["id"]
        async with tenant_session(rep["workspace_id"], rep["user_id"], actor_kind="human_api") as s:
            await s.execute(
                text("DELETE FROM memberships WHERE user_id = :u AND org_id = :o"),
                {"u": who["user_id"], "o": rep["workspace_id"]},
            )
        async with tenant_session(op["workspace_id"], op["user_id"], actor_kind="human_api") as s:
            tid = (
                await s.execute(select(UserReport.task_id).where(UserReport.id == uuid.UUID(rid)))
            ).scalar_one()
        r = await c.post(
            "/reports/answer",
            headers=_h(op["token"], op["workspace_id"]),
            json={"task_id": str(tid), "body": "hello"},
        )
        assert r.status_code == 200, r.text
