"""Problem reports with Mycelium over REST and MCP (docs/adr/0130), end to
end against Postgres: the platform administrator sets where reports go, a
person in another workspace files one, the operator answers from the task,
and each is told on their own channels.
"""

from __future__ import annotations

import uuid

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests_helpers import stdio_agent

from mycelium_api.main import app
from mycelium_core.bootstrap_admin import ensure_admin
from mycelium_core.db import tenant_session
from mycelium_core.models.notification import Notification
from mycelium_core.services.taxonomy import create_project
from mycelium_mcp.tools_reports import TOOLS

_ADMIN_PW = "Str0ng-Passw0rd!"


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


def _h(token: str, workspace_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Workspace-Id": workspace_id}


async def _signup(c: AsyncClient) -> dict[str, str]:
    r = await c.post(
        "/auth/signup", json={"email": _email(), "password": "pw-strong-123", "workspace_name": "S"}
    )
    assert r.status_code in (200, 201), r.text
    return r.json()


async def _configured(c: AsyncClient) -> tuple[dict[str, str], dict[str, str], uuid.UUID]:
    """An operator with a project, a reporter, and the destination set by the
    platform administrator."""
    op = await _signup(c)
    rep = await _signup(c)
    async with tenant_session(op["workspace_id"], op["user_id"], actor_kind="human_api") as s:
        project = (
            await create_project(
                s,
                org_id=uuid.UUID(op["workspace_id"]),
                actor_id=uuid.UUID(op["user_id"]),
                name="mycelium",
            )
        ).id
    admin_email = _email()
    await ensure_admin(admin_email, _ADMIN_PW)
    at = (await c.post("/auth/login", json={"email": admin_email, "password": _ADMIN_PW})).json()[
        "token"
    ]
    admin = {"Authorization": f"Bearer {at}", "X-Admin-Mode": "1"}
    body = {
        "mode": "here",
        "org_id": op["workspace_id"],
        "project_tag_id": str(project),
        "user_id": op["user_id"],
    }
    # Only an elevated platform administrator sets it.
    assert (
        await c.put("/admin/reports", headers=_h(op["token"], op["workspace_id"]), json=body)
    ).status_code == 403
    r = await c.put("/admin/reports", headers=admin, json=body)
    assert r.status_code == 200, r.text
    return op, rep, project


async def test_a_reporter_files_and_the_operator_answers_from_the_task() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        op, rep, _project = await _configured(c)
        rh = _h(rep["token"], rep["workspace_id"])
        oh = _h(op["token"], op["workspace_id"])

        assert (await c.get("/reports/availability", headers=rh)).json() == {"available": True}
        filed = await c.post(
            "/reports",
            headers=rh,
            json={
                "body": "Saving a note loses the last line\nsteps: type, press save",
                "interface": "web",
                "context": {"route": "/notes/1", "viewport": "390x844", "build": "2.6.16"},
            },
        )
        assert filed.status_code == 200, filed.text
        report = filed.json()
        assert report["phase"] == "received"
        assert report["task_id"] is None

        # A key the context does not know is refused, not stored.
        bad = await c.post(
            "/reports", headers=rh, json={"body": "x", "context": {"assignee": "someone"}}
        )
        assert bad.status_code == 422

        # The operator finds the task in their workspace and reads the report.
        async with tenant_session(op["workspace_id"], op["user_id"]) as s:
            from mycelium_core.models.user_report import UserReport

            task_id = (
                await s.execute(
                    select(UserReport.task_id).where(UserReport.id == uuid.UUID(report["id"]))
                )
            ).scalar_one()
            told = (
                (
                    await s.execute(
                        select(Notification.kind).where(
                            Notification.user_id == uuid.UUID(op["user_id"])
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert "user_report_new" in told
        seen = await c.post("/reports/for-task", headers=oh, json={"task_id": str(task_id)})
        assert seen.status_code == 200, seen.text
        assert seen.json()["reporter_handle"]
        assert seen.json()["task_id"] == str(task_id)

        # The reporter cannot read the operator's task through the report route.
        assert (
            await c.post("/reports/for-task", headers=rh, json={"task_id": str(task_id)})
        ).status_code == 404

        asked = await c.post(
            "/reports/answer",
            headers=oh,
            json={"task_id": str(task_id), "body": "Which browser?", "asks_answer": True},
        )
        assert asked.status_code == 200, asked.text

        mine = (await c.get("/reports", headers=rh)).json()["reports"]
        assert [(r["phase"], r["unseen"]) for r in mine] == [("awaiting_you", 1)]
        async with tenant_session(rep["workspace_id"], rep["user_id"]) as s:
            told = (
                (
                    await s.execute(
                        select(Notification.kind).where(
                            Notification.user_id == uuid.UUID(rep["user_id"])
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert "user_report_to_reporter" in told

        opened = (
            await c.post("/reports/open", headers=rh, json={"report_id": report["id"]})
        ).json()
        assert [m["body"] for m in opened["messages"]] == ["Which browser?"]
        replied = await c.post(
            "/reports/reply", headers=rh, json={"report_id": report["id"], "body": "Safari 19"}
        )
        assert replied.status_code == 200, replied.text
        assert replied.json()["phase"] == "received"


async def test_an_agent_files_on_its_persons_behalf_over_mcp_and_says_so() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _op, rep, _project = await _configured(c)
    await stdio_agent(rep["token"], rep["workspace_id"], scope=["reports:read", "reports:write"])
    out = await TOOLS["report_problem"](
        token=rep["token"],
        org_id=rep["workspace_id"],
        body="task_pull answers queue_empty while a task is in todo",
        interface="mcp",
    )
    assert out["phase"] == "received"
    assert out["filed_by_agent"]
    listed = await TOOLS["my_reports"](token=rep["token"], org_id=rep["workspace_id"])
    assert [r["id"] for r in listed["reports"]] == [out["id"]]


async def test_without_reports_scope_an_agent_token_cannot_file() -> None:
    """The scope is checked at the door a credential comes through: here
    REST with an agent token granted ``tasks:read`` only. (Calling the MCP
    tool's Python function directly skips the gateway that checks it, so it
    is not the door to measure.)"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _op, rep, _project = await _configured(c)
        raw = await stdio_agent(rep["token"], rep["workspace_id"], scope=["tasks:read"])
        r = await c.post(
            "/reports", headers=_h(raw, rep["workspace_id"]), json={"body": "should be refused"}
        )
        assert r.status_code == 403, r.text
        allowed = await stdio_agent(
            rep["token"], rep["workspace_id"], scope=["reports:read", "reports:write"]
        )
        ok = await c.post(
            "/reports", headers=_h(allowed, rep["workspace_id"]), json={"body": "allowed"}
        )
        assert ok.status_code == 200, ok.text
