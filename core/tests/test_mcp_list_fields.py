"""``fields`` on the lists that take it: a name the list does not serve is
refused, never dropped (task 41a8d1f3).

Seen failing on 983e654b: ``list_tasks(fields=['zzz_not_a_field',
'required_capabilities', 'offered', 'updated_at'])`` answered rows with the
``id`` alone, so a caller could not tell a column that does not exist from one
the list does not serve, and the same call on the other three lists did the
same. A served column that was empty was left out as well.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from mycelium_core.db import admin_session
from mycelium_core.operations.notes_views import NoteListOut
from mycelium_core.services.auth import signup
from mycelium_mcp.gateway import execute_tool
from mycelium_mcp.server import _PRINCIPAL, AttachmentRow, TaskRow, TimeEntryRow

_SERVED = {
    "list_tasks": frozenset(TaskRow.__annotations__),
    "list_time_entries": frozenset(TimeEntryRow.__annotations__),
    "list_attachments": frozenset(AttachmentRow.__annotations__),
    "list_notes": frozenset(NoteListOut.model_fields),
}


@pytest.fixture
async def workspace() -> AsyncIterator[None]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="ListFields",
        )
    held = _PRINCIPAL.set((r.user_id, r.org_id, None))
    yield
    _PRINCIPAL.reset(held)


async def _rows(tool: str, **arguments: Any) -> list[dict[str, Any]]:
    out = await execute_tool(tool, arguments)
    assert "error" not in out, out
    rows: list[dict[str, Any]] = out["items"] if isinstance(out, dict) else out
    return rows


@pytest.mark.parametrize("tool", sorted(_SERVED))
async def test_a_name_the_list_does_not_serve_is_refused(workspace: None, tool: str) -> None:
    arguments: dict[str, Any] = {"fields": ["id", "zzz_not_a_field", "also_not"]}
    if tool == "list_attachments":
        task = await execute_tool("create_task", {"title": "one"})
        arguments["task_id"] = task["id"]
    err = (await execute_tool(tool, arguments))["error"]
    assert err["code"] == "list.field_unknown"
    assert err["params"]["unknown"] == "zzz_not_a_field, also_not"
    assert set(err["params"]["served"].split(", ")) == _SERVED[tool]
    assert "zzz_not_a_field" in err["detail"] and err["params"]["served"] in err["detail"]


async def test_every_column_of_a_task_can_be_asked_for_alone(workspace: None) -> None:
    """One task with nothing optional set, so an empty column is there to be
    told from a refused one."""
    made = await execute_tool("create_task", {"title": "bare"})
    for name in _SERVED["list_tasks"]:
        (row,) = await _rows("list_tasks", fields=[name])
        assert set(row) == {"id", name}, name
        assert row["id"] == made["id"]


async def test_every_column_of_a_time_entry_can_be_asked_for_alone(workspace: None) -> None:
    task = await execute_tool("create_task", {"title": "timed"})
    start = dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)
    entry = await execute_tool(
        "add_time_entry",
        {"task_id": task["id"], "started_at": start.isoformat(), "duration_seconds": 60},
    )
    assert "id" in entry, entry
    for name in _SERVED["list_time_entries"]:
        (row,) = await _rows("list_time_entries", fields=[name])
        assert set(row) == {"id", name}, name


async def test_the_columns_on_request_say_what_get_task_says(workspace: None) -> None:
    held = await execute_tool(
        "create_task", {"title": "asks", "required_capabilities": ["scala", "web"]}
    )
    offered = await execute_tool("task_offer", {"task_id": held["id"]})
    assert "error" not in offered, offered
    await execute_tool("create_task", {"title": "plain"})
    asked = ["required_capabilities", "offered", "updated_at"]
    rows = await _rows("list_tasks", fields=asked)
    assert len(rows) == 2
    for row in rows:
        task = await execute_tool("get_task", {"task_id": row["id"]})
        assert {k: row[k] for k in asked} == {k: task[k] for k in asked}
    # The comparison saw both values of the two columns that have two.
    assert {row["offered"] for row in rows} == {True, False}
    assert {tuple(row["required_capabilities"]) for row in rows} == {("scala", "web"), ()}
    # And a row nobody asked them of does not pay for them.
    for row in await _rows("list_tasks"):
        assert not set(asked) & set(row)
