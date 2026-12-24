"""Over MCP too, nobody rewrites or deletes a decision record (task 8a7df3a9).

The REST half of the rule is in ``api/tests/test_annotation_agent_owner_rights.py``;
the gate is one (``annotations._require_author_or_admin``), and this checks
that the MCP tools reach it, and that ``list_comments`` reports the record as
not changeable. A comment a person's decision was carried out on is the
record of what was decided (``annotations.is_decision_record``).

Observed failing on 2.6.12 (fc4292c4), before the fix: ``update_comment``
rewrote the record and ``delete_comment`` deleted it.
"""

from __future__ import annotations

import uuid

import pytest
from tests_helpers import stdio_agent

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import ForbiddenError
from mycelium_core.models.annotation import Annotation
from mycelium_core.services import annotations as anno
from mycelium_core.services.auth import signup
from mycelium_mcp.server import (
    add_comment,
    create_task,
    delete_comment,
    list_comments,
    update_comment,
)


async def test_a_decision_record_is_frozen_over_mcp() -> None:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="frozen",
        )
    assert r.token is not None
    token, org = r.token, str(r.org_id)
    await stdio_agent(token, r.org_id)
    task = await create_task(token=token, org_id=org, title="t")
    decision = await add_comment(token=token, org_id=org, task_id=task["id"], body="accept: x")
    citing = await add_comment(token=token, org_id=org, task_id=task["id"], body="applied")
    # Every path that carries out a decision marks its comment through
    # ``record_decision`` (core/tests/test_accept_on_decision.py,
    # core/tests/test_garden_review_on_decision.py); the gate reads the mark.
    async with tenant_session(org, str(r.user_id)) as s:
        row = await s.get(Annotation, uuid.UUID(decision["id"]))
        assert row is not None
        await anno.record_decision(
            s, anno.CitedDecision(row, row.version), org_id=r.org_id, actor_id=r.user_id
        )

    flags = {
        c["id"]: c["can_change"]
        for c in (await list_comments(token=token, org_id=org, task_id=task["id"]))["items"]
    }
    assert flags == {decision["id"]: False, citing["id"]: True}

    with pytest.raises(ForbiddenError) as edit_refused:
        await update_comment(
            token=token,
            org_id=org,
            comment_id=decision["id"],
            body="accept: something else",
            expected_version=decision["version"],
        )
    assert "decision_record" in str(edit_refused.value.code)
    with pytest.raises(ForbiddenError):
        await delete_comment(
            token=token, org_id=org, comment_id=decision["id"], expected_version=decision["version"]
        )
    # The comment that is not a record stays the author's to change.
    out = await update_comment(
        token=token,
        org_id=org,
        comment_id=citing["id"],
        body="applied, reworded",
        expected_version=citing["version"],
    )
    assert out["version"] == citing["version"] + 1
