"""Seventh non-author check of the read budget on task texts (task 0fa73a5c,
round 6), through the gateway, on 98b81856.

The waits of a task are now named in brief when they do not all fit, and cut
past that, with the call that has them whole beside them. That call is
``list_dependencies``, which asks for ``dependencies:read``, while the reads
and the takes that carry ``held_back_by`` ask for ``tasks:read`` and
``tasks:write``. So a credential without ``dependencies:read`` is refused by
the only call it is given.

Observed on 98b81856 with ``tasks:read`` and ``tasks:write``: at 300 waits
``get_task`` and ``task_lease_acquire`` name each by task and title, and why
each holds, who set it and its ``dependency_id`` can be read nowhere; at 1,000
``get_task`` names 342 and a take 319. ``list_dependencies`` answers
``mcp.scope_denied`` both times. With the ``core/src`` and ``mcp/src`` of
22702991 the same credential is given all 300 waits whole, with their reasons,
in 67,199 bytes for ``get_task``.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from test_read_budget_inventory import _calls  # type: ignore[import-not-found]
from test_task_context_reads_bound import _many_incoming  # type: ignore[import-not-found]
from test_task_read_budget import _agent, _call  # type: ignore[import-not-found]
from test_verify_0fa73a5c_r5 import _waits, _worker  # type: ignore[import-not-found]

from mycelium_mcp import read_budget
from mycelium_mcp.gateway import _wire, execute_tool
from mycelium_mcp.server import _PRINCIPAL_SCOPE

LIMIT = read_budget.READ_BUDGET_BYTES + read_budget.ANSWER_ENVELOPE_BYTES
TASKS_ONLY = ["tasks:read", "tasks:write"]


async def _under(scope: list[str], name: str, **arguments: Any) -> Any:
    reset = _PRINCIPAL_SCOPE.set(scope)
    try:
        return await execute_tool(name=name, arguments=arguments)
    finally:
        _PRINCIPAL_SCOPE.reset(reset)


@pytest.mark.parametrize("read", ["get_task", "task_lease_acquire"])
@pytest.mark.parametrize("count", [300, 1_000])
async def test_the_call_named_for_cut_waits_answers_the_same_caller(count: int, read: str) -> None:
    """Every wait, with why it holds, is in the answer or in what the calls
    and cursors it gives answer to the credential that was given them."""
    async with _agent():
        task_id, _project, _queued = await _many_incoming(0)
        await _waits(task_id, count)
        worker = {"worker_id": await _worker("w")} if read == "task_lease_acquire" else {}
        got = await _under(TASKS_ONLY, read, task_id=task_id, **worker)
        assert "error" not in got, got
        assert len(_wire(got).text.encode()) <= LIMIT
        rows = {r["task_id"]: r for r in got["held_back_by"]}
        shown = len(rows)
        refused = []
        for name, arguments in _calls(got.get("held_back_by_ask", "")):
            page: Any = {}
            while not page or page.get("next_cursor"):
                more = {"cursor": page["next_cursor"]} if page else {}
                page = await _under(TASKS_ONLY, name, **arguments, **more)
                if "error" in page:
                    refused.append((name, page["error"]["code"]))
                    break
                for r in page["items"]:
                    rows[r["predecessor_id"]] = r
        cursor = got.get("held_back_by_cursor")
        while cursor:
            page = await _under(TASKS_ONLY, read, task_id=task_id, cursor=cursor)
            rows |= {r["task_id"]: r for r in page["held_back_by"]}
            cursor = page.get("held_back_by_cursor")
    print(f"{read}, {count} waits: {shown} shown, {len(rows)} reachable, refused {refused}")
    assert not refused, refused
    assert len(rows) == count
    assert all(r.get("reason") for r in rows.values()), "why a wait holds is told nowhere"


async def test_a_contract_and_steps_of_another_workspace_read_as_absent() -> None:
    """The text cursor and the read this round added, taken to a workspace
    that does not own the task."""
    async with _agent():
        made = await _call("create_task", title="theirs")
        await _call(
            "task_contract_set",
            task_id=made["id"],
            assertions=[{"number": 1, "kind": "judgment", "statement": "x"}],
            sections={s: "漢字" * 3_900 for s in ("goal", "scope")},
        )
        contract = await _call("task_contract_get", task_id=made["id"])
        cursor = contract["contract"]["sections"]["scope_cursor"]
        assert (await _call("read_text", cursor=cursor))["text"]
    async with _agent():
        for name, arguments in (
            ("read_text", {"cursor": cursor}),
            ("task_steps", {"task_id": str(uuid.UUID(int=int(made["id"], 16) << 96))}),
        ):
            got = await execute_tool(name=name, arguments=arguments)
            assert "not_found" in got["error"]["code"], (name, got)
