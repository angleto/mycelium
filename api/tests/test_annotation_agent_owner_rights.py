"""A person may change the comments their own agents wrote, and nobody may
rewrite a decision record (task 8a7df3a9).

Before this change ``ChangeRights`` admitted only the author and an admin.
In the web an admin acts as a member by default, so the person could not
correct a draft their own assistant had written for them (comment a5a99bb3
on task 2b8e4259) without elevating. And a comment a suggestion had been
accepted on (``decision_comment_id``) could be rewritten by its author,
making the record say something other than what was decided.

Observed failing on 2.6.12 (fc4292c4), before the fix: the owner acting as
a member read ``can_change`` False on the agent's comment and its PATCH
answered 403; the PATCH of the decision record answered 200.

Every case is asserted on the flag and on the act, so the read and the gate
cannot drift.
"""

from __future__ import annotations

import uuid

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from mycelium_api.main import app
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.mcp_scopes import VALID_SCOPE_KEYS
from mycelium_core.models.annotation import Annotation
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


async def _setup() -> tuple[uuid.UUID, uuid.UUID, str, str]:
    owner_email, member_email = _email(), _email()
    async with admin_session() as s:
        a = await signup(s, email=owner_email, password="pw-strong-123", org_name="OWNERS")
        b = await signup(s, email=member_email, password="pw-strong-123", org_name="OTHER")
    async with tenant_session(str(a.org_id), str(a.user_id)) as s:
        await mem_svc.add_member(
            s, org_id=a.org_id, actor_id=a.user_id, email=member_email, role="member"
        )
    assert a.token and b.token
    async with admin_session() as s:
        owner_id = (
            await s.execute(
                select(User.id)
                .join(Membership, Membership.user_id == User.id)
                .where(Membership.org_id == a.org_id, Membership.role == "owner")
            )
        ).scalar_one()
    return a.org_id, owner_id, a.token, b.token


async def _agent_headers(
    c: AsyncClient, org: uuid.UUID, owner_id: uuid.UUID, label: str
) -> dict[str, str]:
    """REST headers of a new assistant the owner owns, acting as a member, with
    an open worker (writes by an agent need one)."""
    async with tenant_session(str(org), str(owner_id)) as s:
        made = await ai_svc.create_assistant(
            s, org_id=org, actor_id=owner_id, label=label, scope=sorted(VALID_SCOPE_KEYS)
        )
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
    h = _h(raw, org, "member")
    w = await c.post("/tasks/workers", headers=h, json={"label": label})
    assert w.status_code == 200, w.text
    h["X-Mycelium-Worker"] = w.json()["id"]
    return h


async def _comment(c: AsyncClient, h: dict[str, str], tid: str, body: str) -> str:
    r = await c.post(
        "/annotations/comment",
        headers=h,
        json={"doc_kind": "task_description", "doc_id": tid, "body": body},
    )
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


async def _flag(c: AsyncClient, h: dict[str, str], tid: str, cid: str) -> bool:
    r = await c.get(
        "/annotations", headers=h, params={"doc_kind": "task_description", "doc_id": tid}
    )
    assert r.status_code == 200, r.text
    return bool({x["id"]: x["can_change"] for x in r.json()}[cid])


async def _version(c: AsyncClient, h: dict[str, str], cid: str) -> int:
    r = await c.get(f"/annotations/{cid}", headers=h)
    assert r.status_code == 200, r.text
    return int(r.json()["version"])


async def _edit(c: AsyncClient, h: dict[str, str], cid: str, body: str) -> tuple[int, str]:
    r = await c.patch(
        f"/annotations/{cid}",
        headers=h,
        json={"body": body, "expected_version": await _version(c, h, cid)},
    )
    return r.status_code, r.text


async def _delete(c: AsyncClient, h: dict[str, str], cid: str) -> tuple[int, str]:
    r = await c.delete(
        f"/annotations/{cid}",
        headers=h,
        params={"expected_version": await _version(c, h, cid)},
    )
    return r.status_code, r.text


async def test_a_person_and_their_agents_change_their_comments_and_nobody_else() -> None:
    org, owner_id, owner_token, member_token = await _setup()
    owner_as_member = _h(owner_token, org, "member")
    member = _h(member_token, org, "member")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        drafter = await _agent_headers(c, org, owner_id, "drafter")
        other_agent = await _agent_headers(c, org, owner_id, "other")
        tid = str(
            (await c.post("/tasks", headers=owner_as_member, json={"title": "t"})).json()["id"]
        )
        draft = await _comment(c, drafter, tid, "Dear Diego, a draft")
        kept = await _comment(c, drafter, tid, "a second draft, to delete")

        # The person who owns the drafter, acting as a plain member.
        assert await _flag(c, owner_as_member, tid, draft) is True
        status, text = await _edit(c, owner_as_member, draft, "Dear Diego, corrected")
        assert status == 200, text
        status, text = await _delete(c, owner_as_member, kept)
        assert status == 200, text

        # Another person does not own the drafter.
        assert await _flag(c, member, tid, draft) is False
        status, _ = await _edit(c, member, draft, "rewritten by someone else")
        assert status == 403

        # Another assistant of the same person acts for that person, so it
        # may change what the person may: its sibling's draft included.
        assert await _flag(c, other_agent, tid, draft) is True
        status, text = await _edit(c, other_agent, draft, "Dear Diego, folded in")
        assert status == 200, text

        # A model folds the person's remarks into the person's own comment,
        # on request: the use the first version of this rule took away.
        persons = await _comment(c, owner_as_member, tid, "the person's own words")
        as_owner = {**drafter, "X-Workspace-Role": "owner"}
        assert await _flag(c, drafter, tid, persons) is True
        status, text = await _edit(c, drafter, persons, "the person's words, integrated")
        assert status == 200, text

        # Someone else's words are theirs to decide: even on a token that
        # acts as the owner, a model takes no admin branch.
        theirs = await _comment(c, member, tid, "another person's words")
        assert await _flag(c, as_owner, tid, theirs) is False
        status, text = await _edit(c, as_owner, theirs, "rewritten by the agent")
        assert status == 403, text
        assert "annotation.model_not_author" in text, text

        # The drafter still changes its own.
        status, text = await _edit(c, drafter, draft, "Dear Diego, the agent's revision")
        assert status == 200, text


async def test_nobody_may_rewrite_or_delete_a_decision_record() -> None:
    org, owner_id, owner_token, _ = await _setup()
    owner = _h(owner_token, org, "owner")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post(
            "/tasks", headers=owner, json={"title": "t", "description": "the old text here"}
        )
        tid = str(r.json()["id"])
        decision = await _comment(c, owner, tid, "accept: go with the new text")
        r = await c.post(
            "/annotations/suggestion",
            headers=owner,
            json={
                "doc_kind": "task_description",
                "doc_id": tid,
                "original_text": "old",
                "proposed_text": "new",
            },
        )
        assert r.status_code == 200, r.text
        suggestion = uuid.UUID(r.json()["id"])
        # The acceptance on a decision writes this column; the guard reads it.
        async with tenant_session(str(org), str(owner_id)) as s:
            done = await s.execute(
                update(Annotation)
                .where(Annotation.id == suggestion)
                .values(decision_comment_id=uuid.UUID(decision))
                .returning(Annotation.id)
            )
            assert done.scalar_one()

        assert await _flag(c, owner, tid, decision) is False
        status, text = await _edit(c, owner, decision, "accept: something else")
        assert status == 403, text
        assert "annotation.decision_record" in text, text
        status, text = await _delete(c, owner, decision)
        assert status == 403, text
        assert "annotation.decision_record" in text, text
