"""Over MCP, who may change a comment, and what ``can_change`` says about it
(task 8a7df3a9).

The REST half is ``api/tests/test_annotation_agent_owner_rights.py``. The
rule is one (``annotations.ChangeRights``), and so is what a read reports
about it (``annotations.changeable_among``); this checks that the MCP tools
reach both, with every call a model's, as every MCP call is:

- the person's model (a bare token of the person) edits and deletes the
  comments of the person's assistant, and the person's own;
- the person's assistant edits the person's own comment, on request;
- another member's model is refused on that assistant's comment;
- the person's model, on a token whose recorded role is owner, is refused on
  another person's comment: a model takes no admin branch.

``list_comments`` reports ``can_change`` for each, and it agrees with the act.

Observed failing against three mutants of ``ChangeRights.allows``, each
alone, on this branch: without the owner clause (``owned_identity_ids``) the
owner's model was refused on the assistant's comment; with the admin branch
open to a model again the owner's model rewrote the other person's comment;
without the person clause (``person_identity_id``) the assistant was refused
on the person's comment. Before this file no MCP test failed on any of them
(verification comment b00f0e5f). The ``can_change`` assertions failed on
92b3ee70 itself, whose ``list_comments`` carried no such key.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from tests_helpers import as_agent, stdio_agent

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.mcp_scopes import VALID_SCOPE_KEYS
from mycelium_core.services import memberships as mem_svc
from mycelium_core.services.auth import signup
from mycelium_mcp.server import (
    add_comment,
    create_task,
    delete_comment,
    list_comments,
    update_comment,
)


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def _flags(org: str, task_id: str) -> dict[str, bool]:
    rows: list[dict[str, Any]] = (await list_comments(token="", org_id=org, task_id=task_id))[
        "items"
    ]
    return {r["id"]: r["can_change"] for r in rows}


async def _version(org: str, task_id: str, comment_id: str) -> int:
    rows = (await list_comments(token="", org_id=org, task_id=task_id))["items"]
    return int(next(r["version"] for r in rows if r["id"] == comment_id))


async def _edit(org: str, task_id: str, comment_id: str, body: str) -> dict[str, Any]:
    return await update_comment(
        token="",
        org_id=org,
        comment_id=comment_id,
        body=body,
        expected_version=await _version(org, task_id, comment_id),
    )


async def _delete(org: str, task_id: str, comment_id: str) -> dict[str, Any]:
    return await delete_comment(
        token="",
        org_id=org,
        comment_id=comment_id,
        expected_version=await _version(org, task_id, comment_id),
    )


async def test_over_mcp_a_person_and_their_agents_change_their_comments_and_nobody_else() -> None:
    owner_email, member_email = _email(), _email()
    async with admin_session() as s:
        a = await signup(s, email=owner_email, password="pw-strong-123", org_name="OWNERS")
        b = await signup(s, email=member_email, password="pw-strong-123", org_name="OTHER")
    assert a.token and b.token
    async with tenant_session(str(a.org_id), str(a.user_id)) as s:
        await mem_svc.add_member(
            s, org_id=a.org_id, actor_id=a.user_id, email=member_email, role="member"
        )
    org = str(a.org_id)
    # The person's model, on a bare token of the person (recorded role owner).
    persons_model = await stdio_agent(a.token, a.org_id)
    # An assistant the person owns, writing for them.
    drafter = await stdio_agent(a.token, a.org_id, scope=sorted(VALID_SCOPE_KEYS))
    # Another member's model.
    members_model = await stdio_agent(b.token, a.org_id)

    async with as_agent(persons_model):
        tid = str((await create_task(token="", org_id=org, title="t"))["id"])
        persons = (await add_comment(token="", org_id=org, task_id=tid, body="my words"))["id"]
    async with as_agent(drafter):
        draft = (await add_comment(token="", org_id=org, task_id=tid, body="a draft"))["id"]
        kept = (await add_comment(token="", org_id=org, task_id=tid, body="to delete"))["id"]
    async with as_agent(members_model):
        theirs = (await add_comment(token="", org_id=org, task_id=tid, body="their words"))["id"]

    # The person's model changes the assistant's comments: the owner clause.
    async with as_agent(persons_model):
        flags = await _flags(org, tid)
        assert flags[draft] is True
        assert flags[kept] is True
        await _edit(org, tid, draft, "a draft, corrected by the person's model")
        await _delete(org, tid, kept)

    # The assistant folds remarks into the person's own comment: the person
    # clause, for a model acting for that person.
    async with as_agent(drafter):
        assert (await _flags(org, tid))[persons] is True
        await _edit(org, tid, persons, "my words, integrated")

    # Another member does not own the assistant, and neither edits nor
    # deletes what it wrote.
    async with as_agent(members_model):
        assert (await _flags(org, tid))[draft] is False
        with pytest.raises(ForbiddenError) as edited:
            await _edit(org, tid, draft, "rewritten by someone else")
        assert edited.value.code == MessageCode.ANNOTATION_MODEL_NOT_AUTHOR
        with pytest.raises(ForbiddenError):
            await _delete(org, tid, draft)

    # Another person's words are theirs to decide: the person's model takes
    # no admin branch, though its token's role is owner.
    async with as_agent(persons_model):
        assert (await _flags(org, tid))[theirs] is False
        with pytest.raises(ForbiddenError) as edited:
            await _edit(org, tid, theirs, "rewritten by the owner's model")
        assert edited.value.code == MessageCode.ANNOTATION_MODEL_NOT_AUTHOR
        with pytest.raises(ForbiddenError):
            await _delete(org, tid, theirs)
