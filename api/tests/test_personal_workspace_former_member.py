"""A workspace marked personal is read by nobody else: also not by a former member.

The served instructions (mcp/src/mycelium_mcp/server.py, task 0c5e42dd) say
"A workspace its owner marks personal is read by nobody else". Marking needs
the owner to be the only member, so a collaborator is removed first. A
credential that collaborator minted while a member, bound to this workspace,
is the reader this file asks about: ``credential_reaches_workspace``
(migration 0059) answers true for every non-account binding, and removing a
member (``remove_org_member``) revokes nothing.
"""

from __future__ import annotations

import uuid

from httpx import ASGITransport, AsyncClient

from mycelium_api.main import app

SCOPE = ["tasks:read", "tasks:write", "notes:read", "notes:write"]


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def _signup(c: AsyncClient, name: str) -> tuple[dict[str, str], str, str]:
    email = _email()
    su = (
        await c.post(
            "/auth/signup",
            json={"email": email, "password": "pw-strong-123", "workspace_name": name},
        )
    ).json()
    headers = {"Authorization": f"Bearer {su['token']}", "X-Workspace-Id": su["workspace_id"]}
    me = (await c.get("/auth/me", headers=headers)).json()
    return headers, email, str(me.get("id") or me.get("user_id"))


async def test_a_former_members_workspace_credential_does_not_read_a_personal_workspace() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, _, _ = await _signup(c, "Home")
        home = owner["X-Workspace-Id"]
        as_owner = {**owner, "X-Workspace-Role": "owner"}
        other, other_email, other_id = await _signup(c, "Theirs")

        added = await c.post(
            "/workspaces/me/members", headers=as_owner, json={"email": other_email, "role": "admin"}
        )
        assert added.status_code == 200, added.text

        # The collaborator, while a member, connects a tool bound to this workspace.
        as_member = {"Authorization": other["Authorization"], "X-Workspace-Id": home}
        created = await c.post(
            "/ai-assistants",
            headers=as_member,
            json={
                "label": "Their connector",
                "provider": "test",
                "scope": SCOPE,
                "workspace_binding": "workspace",
            },
        )
        assert created.status_code in (200, 201), created.text
        theirs = {
            "Authorization": f"Bearer {created.json()['raw_secret']}",
            "X-Workspace-Id": home,
        }
        assert (await c.get("/tasks", headers=theirs)).status_code == 200

        # The owner removes them and marks the workspace personal.
        rm = await c.delete(f"/workspaces/me/members/{other_id}", headers=as_owner)
        assert rm.status_code in (200, 204), rm.text
        marked = await c.post(
            f"/workspaces/{home}/personal", headers={"Authorization": owner["Authorization"]}
        )
        assert marked.status_code == 204, marked.text

        # Something only the owner should read from now on.
        made = await c.post("/tasks", headers=owner, json={"title": "blood pressure 2026-12-08"})
        assert made.status_code == 200, made.text

        r = await c.get("/tasks", headers=theirs)
        assert r.status_code in (401, 403), (
            "a former member's credential read the personal workspace: "
            f"{r.status_code} {r.text[:300]}"
        )
