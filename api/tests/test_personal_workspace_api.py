"""The personal workspace over REST (docs/adr/0101).

The rules themselves are asserted against the database in
``core/tests/test_personal_workspace.py``; this file asserts what a client
sees: the owner marks and unmarks, the flag is on the read schemas, the
refusals carry their codes, and an account-wide credential is refused in a
personal workspace while it keeps working in an ordinary one and while a
credential minted for the personal workspace keeps working there.

Seen failing on 2026-12-06 with ``_admit_credential`` removed from
``tenant_session``: the account credential got 200 in the personal workspace.
"""

from __future__ import annotations

import uuid

from httpx import AsyncClient
from tests_helpers import StepUpTransport

from mycelium_api.main import app

PANEL_SCOPE = [
    "tasks:read",
    "tasks:write",
    "notes:read",
    "notes:write",
]


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def _signup(c: AsyncClient, name: str = "Home") -> tuple[dict[str, str], str]:
    email = _email()
    su = (
        await c.post(
            "/auth/signup",
            json={"email": email, "password": "pw-strong-123", "workspace_name": name},
        )
    ).json()
    headers = {
        "Authorization": f"Bearer {su['token']}",
        "X-Workspace-Id": su["workspace_id"],
        "X-Workspace-Role": "owner",
    }
    return headers, email


def _bearer(h: dict[str, str]) -> dict[str, str]:
    return {"Authorization": h["Authorization"]}


async def _credential(c: AsyncClient, headers: dict[str, str], binding: str) -> tuple[int, str]:
    created = await c.post(
        "/ai-assistants",
        headers=headers,
        json={
            "label": "Connector",
            "provider": "test",
            "scope": PANEL_SCOPE,
            "workspace_binding": binding,
        },
    )
    if created.status_code not in (200, 201):
        return created.status_code, created.text
    return created.status_code, str(created.json()["raw_secret"])


async def test_the_owner_marks_and_unmarks_and_the_flag_is_read_back() -> None:
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner, _ = await _signup(c)
        ws = owner["X-Workspace-Id"]
        assert (await c.get("/workspaces/me", headers=owner)).json()["personal"] is False

        r = await c.post(f"/workspaces/{ws}/personal", headers=_bearer(owner))
        assert r.status_code == 204, r.text
        listed = {w["id"]: w for w in (await c.get("/workspaces", headers=_bearer(owner))).json()}
        assert listed[ws]["personal"] is True
        assert (await c.get("/workspaces/me", headers=owner)).json()["personal"] is True

        r = await c.delete(f"/workspaces/{ws}/personal", headers=_bearer(owner))
        assert r.status_code == 204, r.text
        assert (await c.get("/workspaces/me", headers=owner)).json()["personal"] is False


async def test_marking_with_another_member_is_refused_and_says_why() -> None:
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner, _ = await _signup(c)
        guest, guest_email = await _signup(c, "Guest")
        added = await c.post(
            "/workspaces/me/members", headers=owner, json={"email": guest_email, "role": "guest"}
        )
        assert added.status_code == 200, added.text

        r = await c.post(f"/workspaces/{owner['X-Workspace-Id']}/personal", headers=_bearer(owner))
        assert r.status_code == 400, r.text
        assert r.json()["code"] == "workspace.personal_not_sole"
        assert "member" in r.json()["detail"]

        # The guest is not the owner: refused for that reason.
        r = await c.post(f"/workspaces/{owner['X-Workspace-Id']}/personal", headers=_bearer(guest))
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "workspace.not_owner"


async def test_nobody_else_is_added_to_a_personal_workspace() -> None:
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner, _ = await _signup(c)
        _, other_email = await _signup(c, "Other")
        await c.post(f"/workspaces/{owner['X-Workspace-Id']}/personal", headers=_bearer(owner))
        for role in ("member", "guest"):
            r = await c.post(
                "/workspaces/me/members", headers=owner, json={"email": other_email, "role": role}
            )
            assert r.status_code == 400, r.text
            assert r.json()["code"] == "workspace.personal_members_refused"


async def test_an_account_credential_is_refused_in_a_personal_workspace_only() -> None:
    """Minted in an ordinary workspace, which then becomes personal: the
    case where the credential's own home is the personal workspace. It
    keeps working in the holder's other, ordinary workspace."""
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner, _ = await _signup(c)
        home = owner["X-Workspace-Id"]
        other = (await c.post("/workspaces", headers=owner, json={"name": "Work"})).json()["id"]
        status, secret = await _credential(c, owner, "account")
        assert status in (200, 201), secret
        token = {"Authorization": f"Bearer {secret}"}

        assert (await c.get("/tasks", headers={**token, "X-Workspace-Id": home})).status_code == 200

        r = await c.post(f"/workspaces/{home}/personal", headers=_bearer(owner))
        assert r.status_code == 204, r.text

        for method, path in (("GET", "/tasks"), ("POST", "/tasks"), ("GET", "/notes")):
            res = await c.request(
                method,
                path,
                headers={**token, "X-Workspace-Id": home},
                json={"title": "x"} if method == "POST" else None,
            )
            assert res.status_code == 403, (method, path, res.text)
            assert res.json()["code"] == "agent.personal_workspace"

        res = await c.get("/tasks", headers={**token, "X-Workspace-Id": other})
        assert res.status_code == 200, res.text

        # And it is not told it may act there.
        listed = (await c.get("/agent/workspaces", headers=token)).json()
        ids = {w["id"] for w in listed["workspaces"]}
        assert home not in ids and other in ids

        # The owner's own session is not a credential and reads it.
        assert (await c.get("/tasks", headers=owner)).status_code == 200


async def test_a_workspace_credential_minted_in_the_personal_workspace_works() -> None:
    """How the owner's own connector reaches their own data."""
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner, _ = await _signup(c)
        home = owner["X-Workspace-Id"]
        await c.post(f"/workspaces/{home}/personal", headers=_bearer(owner))
        status, secret = await _credential(c, owner, "workspace")
        assert status in (200, 201), secret
        headers = {"Authorization": f"Bearer {secret}", "X-Workspace-Id": home}
        # A connector writes on a task as a working session of its own
        # (docs/adr/0115).
        w = await c.post("/tasks/workers", headers=headers, json={"label": "connector"})
        assert w.status_code == 200, w.text
        writes = {**headers, "X-Mycelium-Worker": str(w.json()["id"])}
        assert (await c.post("/tasks", headers=writes, json={"title": "bp"})).status_code == 200
        assert (await c.get("/tasks", headers=headers)).status_code == 200


async def test_no_account_credential_is_minted_in_a_personal_workspace() -> None:
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner, _ = await _signup(c)
        await c.post(f"/workspaces/{owner['X-Workspace-Id']}/personal", headers=_bearer(owner))
        status, body = await _credential(c, owner, "account")
        assert status == 400, body
        assert "agent.account_binding_personal" in body


async def test_quick_create_is_refused_when_the_credentials_home_is_personal() -> None:
    """``POST /notes/quick-create`` writes into the credential's home and
    used to open its session by hand, outside the door every other route
    goes through."""
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner, _ = await _signup(c)
        home = owner["X-Workspace-Id"]
        status, secret = await _credential(c, owner, "account")
        assert status in (200, 201), secret
        token = {"Authorization": f"Bearer {secret}"}
        ok = await c.post("/notes/quick-create", headers=token, json={"text": "before"})
        assert ok.status_code == 200, ok.text

        await c.post(f"/workspaces/{home}/personal", headers=_bearer(owner))
        r = await c.post("/notes/quick-create", headers=token, json={"text": "after"})
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "agent.personal_workspace"
