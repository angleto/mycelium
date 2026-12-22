"""Who can be recorded as the author of a revision label (check of task 160c6565)."""

import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from mycelium_api.main import app
from mycelium_core.db import tenant_session
from mycelium_core.services import agent_tokens, ai_assistants
from mycelium_core.services import entity_revisions as revs


async def _signup(c, n):
    r = await c.post(
        "/auth/signup",
        json={
            "email": f"{uuid.uuid4().hex[:8]}@x.com",
            "password": "pw-correct-horse",
            "name": n,
            "workspace_name": n,
        },
    )
    assert r.status_code in (200, 201), r.text
    return r.json()


async def _agent(org, user, scope="cli"):
    async with tenant_session(str(org), str(user)) as s:
        m = await ai_assistants.create_assistant(
            s,
            org_id=org,
            actor_id=user,
            label="C",
            scope=["tasks:read", "tasks:write", "notes:read", "notes:write"],
        )
        return (
            await agent_tokens.mint(
                s, org_id=org, actor_id=user, name="r", scope=scope, assistant_id=m.assistant.id
            )
        ).raw


async def test_doors() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c, "A")
        b = await _signup(c, "B")
        org, user = uuid.UUID(a["workspace_id"]), uuid.UUID(a["user_id"])
        h = {
            "Authorization": f"Bearer {a.get('token') or a.get('access_token')}",
            "X-Workspace-Id": a["workspace_id"],
        }
        ag = {
            **h,
            "Authorization": f"Bearer {await _agent(org, user)}",
            "X-Workspace-Role": "member",
        }
        tid = (await c.post("/tasks", headers=h, json={"title": "T"})).json()["id"]
        r = await c.post("/notes", headers=h, json={"kind": "text", "title": "N", "body": "b"})
        assert r.status_code < 300, r.text
        nid = r.json()["id"]
        for base in (f"/tasks/{tid}", f"/notes/{nid}"):
            rid = (await c.get(f"{base}/revisions", headers=h)).json()[0]["id"]
            u = f"{base}/revisions/{rid}"
            r = await c.patch(u, headers=h, json={"summary": "mine"})
            assert r.json()["summary_author"] == "person", r.text
            # A caller cannot name the author, by body or by header.
            for extra in (
                {},
                {"X-Mycelium-Client": "web"},
                {"X-Mycelium-Channel": "web"},
                {"X-Client": "web", "Origin": "http://t", "User-Agent": "Mozilla/5.0"},
            ):
                r = await c.patch(
                    u, headers={**ag, **extra}, json={"summary": "mine", "summary_author": "person"}
                )
                if r.status_code == 200:
                    assert r.json()["summary_author"] == "model"
            got = (await c.get(f"{base}/revisions", headers=h)).json()[0]
            assert got["summary_author"] in ("model", "person")
            r = await c.patch(u, headers=ag, json={"summary": "mine"})
            assert r.json()["summary_author"] == "model"
            r = await c.patch(u, headers=ag, json={"summary": "  "})
            assert (r.json()["summary"], r.json()["summary_author"]) == (None, None)
            await c.patch(u, headers=h, json={"summary": "mine"})
        # Another workspace neither sees nor labels it, by service or by SQL.
        borg, buser = b["workspace_id"], b["user_id"]
        async with tenant_session(borg, buser) as s:
            n = (
                await s.execute(
                    text("SELECT count(*) FROM entity_revision WHERE id=:r"), {"r": rid}
                )
            ).scalar_one()
            up = await s.execute(
                text("UPDATE entity_revision SET summary='x', summary_author='person' WHERE id=:r"),
                {"r": rid},
            )
            assert (n, up.rowcount) == (0, 0)
        for sql in ("SET summary_author=NULL", "SET summary=NULL", "SET summary_author='robot'"):
            with pytest.raises(DBAPIError):
                async with tenant_session(str(org), str(user)) as s:
                    await s.execute(text(f"UPDATE entity_revision {sql} WHERE id=:r"), {"r": rid})
        for kind, want in (
            ("human_telegram", "model"),
            ("human_stdio", "model"),
            ("mcp_token", "model"),
            ("agent_run", "model"),
            ("system", "system"),
            ("human_direct", "system"),
            ("human_api", "person"),
        ):
            async with tenant_session(str(org), str(user), actor_kind=kind) as s:
                got = await revs.set_summary(s, revision_id=uuid.UUID(rid), summary=f"by {kind}")
                assert got.summary_author == want, kind
