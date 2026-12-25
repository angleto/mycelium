"""F4 MCP co-equality (DB-backed): the timer, manual entries and the
report reuse the same service layer as REST (docs/adr/0001).

Over the stdio transport the caller is a model holding the person's session
token (task 6568cd4d): it reads and reports, and adds a finished entry that
records a model wrote it (docs/adr/0089); it starts no timer, having no
worker of its own; and pausing, correcting and deleting an entry are a
person's, which its tools only propose (``test_person_confirmations``)."""

from __future__ import annotations

import uuid

from tests_helpers import stdio_agent

from mycelium_core.db import admin_session
from mycelium_core.services.auth import signup
from mycelium_core.services.time_tracking import ReportGroup
from mycelium_mcp.server import (
    add_time_entry,
    create_task,
    get_time_entry,
    list_time_entries,
    start_timer,
    stop_timer,
    time_report,
)
from mycelium_mcp.worker_arg import current_worker


async def test_mcp_time_tracking_over_stdio() -> None:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="MCP4",
        )
    token, org = r.token, str(r.org_id)
    await stdio_agent(token, org)

    t = await create_task(token=token, org_id=org, title="MCP timed")
    # A model on stdio has a worker of its own since 2026-12-09 (task
    # 6568cd4d), so it drives its timer as over HTTP.
    worker = str(current_worker())
    e1 = await start_timer(token=token, org_id=org, task_id=t["id"], worker_id=worker)
    assert e1["ended_at"] is None
    stopped = await stop_timer(token=token, org_id=org, worker_id=worker)
    assert stopped["id"] == e1["id"] and stopped["ended_at"] is not None

    added = await add_time_entry(
        token=token,
        org_id=org,
        task_id=t["id"],
        started_at="2026-01-12T09:00:00+00:00",
        duration_seconds=1800,
    )
    got = await get_time_entry(token=token, org_id=org, entry_id=added["id"])
    assert got["entered_by_kind"] == "mcp_token"
    rows = await list_time_entries(token=token, org_id=org)
    assert len(rows) == 2

    rep = await time_report(token=token, org_id=org, group_by=ReportGroup.task)
    trow = next(r for r in rep if r["key"] == t["id"])
    assert trow["seconds"] >= 1800

    # Deleting the entry is the person's: the tool proposes it, and the entry
    # stays until the person confirms.
    from mycelium_mcp.tools_person_acts import TOOLS as PERSON_ACTS

    proposed = await PERSON_ACTS["delete_time_entry"](token=token, org_id=org, entry_id=added["id"])
    assert proposed["status"] == "pending", proposed
    assert len(await list_time_entries(token=token, org_id=org)) == 2
