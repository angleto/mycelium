"""Who may change a comment, read and enforced by one rule (task 6e359650).

`can_change` on every annotation read must say exactly what the edit and the
deletion then do: the author may change their comment, an admin may change
any (by the role the request acts as, so an owner acting as a member is a
member) when the admin is a person, and no model may change an instruction
or, since task 8a7df3a9, a comment of someone other than the person it acts
for. Each case is asserted
twice, on the flag and on the PATCH, so the read and the gate cannot drift.
"""

from __future__ import annotations

import uuid
from typing import Any

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from mycelium_api.main import app
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.mcp_scopes import VALID_SCOPE_KEYS
from mycelium_core.models.membership import Membership
from mycelium_core.models.user import User
from mycelium_core.services import agent_tokens as tokens_svc
from mycelium_core.services import ai_assistants as ai_svc
from mycelium_core.services import memberships as mem_svc
from mycelium_core.services.auth import signup


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


def _h(token: str, org: uuid.UUID, role: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "X-Workspace-Id": str(org),
        "X-Workspace-Role": role,
    }


async def _setup() -> tuple[uuid.UUID, str, str]:
    owner_email, member_email = _email(), _email()
    async with admin_session() as s:
        a = await signup(s, email=owner_email, password="pw-strong-123", org_name="RIGHTS")
        b = await signup(s, email=member_email, password="pw-strong-123", org_name="OWN")
    async with tenant_session(str(a.org_id), str(a.user_id)) as s:
        await mem_svc.add_member(
            s, org_id=a.org_id, actor_id=a.user_id, email=member_email, role="member"
        )
    assert a.token and b.token
    return a.org_id, a.token, b.token


async def _comment(c: AsyncClient, h: dict[str, str], tid: str, body: str) -> str:
    r = await c.post(f"/tasks/{tid}/comments", headers=h, json={"body": body})
    assert r.status_code == 200, r.text
    assert r.json()["can_change"] is True, r.json()
    return str(r.json()["id"])


async def _flags(c: AsyncClient, h: dict[str, str], tid: str) -> dict[str, bool]:
    r = await c.get(
        "/annotations", headers=h, params={"doc_kind": "task_description", "doc_id": tid}
    )
    assert r.status_code == 200, r.text
    return {x["id"]: x["can_change"] for x in r.json()}


async def _edit(c: AsyncClient, h: dict[str, str], cid: str, body: str) -> int:
    version = (await c.get(f"/annotations/{cid}", headers=h)).json()["version"]
    r = await c.patch(
        f"/annotations/{cid}", headers=h, json={"body": body, "expected_version": version}
    )
    return r.status_code


async def test_the_flag_says_what_the_edit_then_does_for_author_member_and_admin() -> None:
    org, owner_token, member_token = await _setup()
    owner = _h(owner_token, org, "owner")
    owner_as_member = _h(owner_token, org, "member")
    member = _h(member_token, org, "member")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        tid = str((await c.post("/tasks", headers=owner, json={"title": "t"})).json()["id"])
        mine = await _comment(c, owner, tid, "the owner's")
        theirs = await _comment(c, member, tid, "the member's")

        cases: list[tuple[str, dict[str, str], dict[str, bool]]] = [
            ("member", member, {mine: False, theirs: True}),
            ("owner acting as member", owner_as_member, {mine: True, theirs: False}),
            ("owner", owner, {mine: True, theirs: True}),
        ]
        for name, h, want in cases:
            assert await _flags(c, h, tid) == want, name
            for cid, allowed in want.items():
                status = await _edit(c, h, cid, f"{name} edits")
                assert (status == 200) == allowed, (name, cid, status)
        # The one read of a single annotation carries it too.
        one = (await c.get(f"/annotations/{mine}", headers=member)).json()
        assert one["can_change"] is False


async def test_no_model_may_change_an_instruction_and_the_flag_says_so() -> None:
    org, owner_token, _member_token = await _setup()
    owner = _h(owner_token, org, "owner")
    async with admin_session() as s:
        owner_id = (
            await s.execute(
                select(User.id)
                .join(Membership, Membership.user_id == User.id)
                .where(Membership.org_id == org, Membership.role == "owner")
            )
        ).scalar_one()
    async with tenant_session(str(org), str(owner_id)) as s:
        made = await ai_svc.create_assistant(
            s, org_id=org, actor_id=owner_id, label="Claude", scope=sorted(VALID_SCOPE_KEYS)
        )
        # The assistant's first token is for MCP; the REST reads under test
        # take a CLI-scoped token bound to the same assistant.
        raw = (
            await tokens_svc.mint(
                s,
                org_id=org,
                actor_id=owner_id,
                name="rest",
                scope="cli",
                assistant_id=made.assistant.id,
            )
        ).raw
    handle = made.assistant.handle
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        agent = {
            "Authorization": f"Bearer {raw}",
            "X-Workspace-Id": str(org),
            "X-Workspace-Role": "owner",
        }
        w = await c.post("/tasks/workers", headers=agent, json={"label": "w"})
        assert w.status_code == 200, w.text
        worker = w.json()["id"]
        agent["X-Mycelium-Worker"] = worker
        tid = str((await c.post("/tasks", headers=owner, json={"title": "t"})).json()["id"])
        r = await c.post(
            "/annotations/comment",
            headers=agent,
            json={"doc_kind": "task_description", "doc_id": tid, "body": "the agent's note"},
        )
        assert r.status_code == 200, r.text
        own = str(r.json()["id"])
        assert r.json()["author_kind"] == "ai_assistant", r.json()
        instruction = await _comment(c, owner, tid, "do this")
        version = (await c.get(f"/annotations/{instruction}", headers=owner)).json()["version"]
        r = await c.post(
            f"/annotations/{instruction}/assign",
            headers=owner,
            json={"expected_version": version, "assignee_handle": handle},
        )
        assert r.status_code == 200, r.text

        plain = await _comment(c, owner, tid, "a plain comment of the owner's")
        flags = await _flags(c, agent, tid)
        # The agent acts for the owner, so it may change the owner's plain
        # comment; only the instruction rule keeps it off the instruction.
        assert (flags[plain], flags[instruction], flags[own]) == (True, False, True), flags
        assert await _edit(c, agent, plain, "integrated by the agent") == 200
        assert await _edit(c, agent, instruction, "rewritten") == 403
        assert await _edit(c, agent, own, "edited") == 200
        owner_flags: dict[str, Any] = await _flags(c, owner, tid)
        assert owner_flags[instruction] is True

        # Another person's comment: the agent's token acts as an owner, yet a
        # model takes no admin branch (task 8a7df3a9, decided 2026-12-16).
        # Until then the agent could rewrite it.
        member = _h(_member_token, org, "member")
        theirs = await _comment(c, member, tid, "a member's comment")
        assert (await _flags(c, agent, tid))[theirs] is False
        assert await _edit(c, agent, theirs, "rewritten") == 403
