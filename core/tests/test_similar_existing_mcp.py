"""Every MCP tool that makes a task or a note says what it resembles
(task afcfc1b2, docs/adr/0136). The rule is tested at the service
(``test_similar_existing``); here, that each answer carries it.

Seen failing on 97643a41: no answer had ``similar_existing``."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from _fake_embedder import FakeEmbedder
from tests_helpers import stdio_agent

from mycelium_core.db import admin_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.services.auth import signup
from mycelium_mcp.gateway import execute_tool


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _agent(scope: list[str] | None = None) -> None:
    async with admin_session() as s:
        r = await signup(
            s, email=f"{uuid.uuid4().hex[:10]}@example.test", password="pw-strong-123", org_name="M"
        )
    assert r.token is not None
    await stdio_agent(r.token, r.org_id, scope=scope)


async def _call(tool: str, **arguments: Any) -> dict[str, Any]:
    got: dict[str, Any] = await execute_tool(tool, arguments)
    assert "error" not in got, got
    return got


async def test_every_creation_names_the_nearest_by_the_id_that_opens_it() -> None:
    await _agent()
    task = await _call("create_task", title="heron count drops")
    note = await _call("create_note", kind="text", title="heron ledger", text="one")

    near_task = {"task_id": task["id"], "title": "heron count drops", "state": "todo"}
    near_note = {"note_id": note["id"], "title": "heron ledger"}
    made = await _call("create_task", title="heron count falls")
    assert near_task in made["similar_existing"]
    derived = await _call("derive_task_from_note", note_id=note["id"], title="heron count drops")
    assert near_task in derived["similar_existing"]

    second = await _call("create_note", kind="text", title="heron ledger", text="two")
    assert near_note in second["similar_existing"]
    third = await _call("create_task_note", task_id=task["id"], title="heron ledger", text="x")
    assert near_note in third["similar_existing"]
    promoted = await _call("promote_note_to_task", note_id=second["id"], title="heron count")
    assert near_task in promoted["similar_existing"]

    # The id is one the surface takes back.
    assert (await _call("get_task", task_id=near_task["task_id"]))["title"] == "heron count drops"


async def test_a_retry_makes_one_task_and_says_the_same() -> None:
    await _agent()
    first = await _call("create_task", title="heron count drops")
    key = uuid.uuid4().hex
    a = await _call("create_task", title="heron count falls", idempotency_key=key)
    b = await _call("create_task", title="heron count falls", idempotency_key=key)
    assert a["id"] == b["id"]
    assert a["similar_existing"] == b["similar_existing"]
    assert first["id"] in [x["task_id"] for x in b["similar_existing"]]


@pytest.mark.parametrize(
    ("scope", "tool", "arguments"),
    [
        (["tasks:write"], "create_task", {"title": "heron"}),
        (["notes:write"], "create_note", {"kind": "text", "title": "heron", "text": "x"}),
        # Reading the other kind is not reading this one.
        (["tasks:write", "notes:read"], "create_task", {"title": "heron"}),
        (
            ["notes:write", "tasks:read"],
            "create_note",
            {"kind": "text", "title": "heron", "text": "x"},
        ),
    ],
)
async def test_who_may_not_read_a_kind_is_shown_no_title_of_it(
    scope: list[str], tool: str, arguments: dict[str, Any]
) -> None:
    """Null and said, not left out: not compared is not "nothing near"."""
    await _agent(scope)
    await _call(tool, **arguments)
    again = await _call(tool, **arguments)
    assert "similar_existing" in again and again["similar_existing"] is None


async def test_out_of_the_index_says_null() -> None:
    await _agent()
    got = await _call("create_task", title="heron", index_scope="none")
    assert got["similar_existing"] is None
