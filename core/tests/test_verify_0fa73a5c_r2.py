"""Third non-author check of the read budget on task texts (task 0fa73a5c, round 2).

Each test attacks a claim of the round through the gateway, and each was
observed failing on 8bd5dbf4, the revision checked, with the figures in its
docstring.
"""

from __future__ import annotations

from typing import Any

from test_read_budget_every_string import _handoff_args  # type: ignore[import-not-found]
from test_task_read_budget import (  # type: ignore[import-not-found]
    _agent,
    _call,
    _contract,
    _window_days,
)
from test_verify_attribution_r3 import _project  # type: ignore[import-not-found]

from mycelium_mcp import read_budget
from mycelium_mcp.gateway import _wire, execute_tool
from mycelium_mcp.server import _PRINCIPAL

BUDGET = read_budget.READ_BUDGET_BYTES
ENVELOPE = read_budget.ANSWER_ENVELOPE_BYTES


def _wire_bytes(out: Any) -> int:
    return len(_wire(out).text.encode())


async def test_a_checkers_take_is_held_to_the_budget() -> None:
    """The start context a take delivers is in the contract's scope. A take
    from a checking station gives the handoff the checker reads whole, past
    the context's own budget, and the render never cuts a composed part, so
    the long handoff fields d7a7bb0a gave cursors to come back whole here.

    On 8bd5dbf4: task_lease_acquire by a checker answered 446,682 bytes, its
    context 362,962 tokens against a budget of 8,000, with the handoff of
    test_read_budget_every_string (task_handoff_get of the same handoff
    stays within the budget)."""
    async with _agent():
        user, org, _token = _PRINCIPAL.get()
        project, states = await _project(org, user, station=True)
        task = await _call(
            "create_task", title="checked", description="breve", tag_ids=[str(project)]
        )
        await _contract(task["id"])
        await _call("task_lease_acquire", task_id=task["id"], include_context=False)
        got = await _call("get_task", task_id=task["id"])
        await _call(
            "set_task_state",
            task_id=task["id"],
            expected_version=got["version"],
            state_id=str(states["working"]),
        )
        await _call("task_lease_acquire", task_id=task["id"], include_context=False)
        await _call("task_handoff_write", **_handoff_args(task["id"]))
        got = await _call("get_task", task_id=task["id"])
        await _call(
            "set_task_state",
            task_id=task["id"],
            expected_version=got["version"],
            state_id=str(states["checking"]),
        )
        checker = (await _call("worker_open", label="checker"))["worker_id"]
        taken = await execute_tool(
            name="task_lease_acquire", arguments={"task_id": task["id"], "worker_id": checker}
        )
    assert "error" not in taken, taken
    assert _wire_bytes(taken) <= BUDGET + ENVELOPE, _wire_bytes(taken)


async def test_a_digest_walk_reads_a_task_that_moves_during_it() -> None:
    """work_digest says every event is on exactly one page. Its keyset is the
    task's last activity, which moves: a task not yet read that gets a
    comment while the walk goes on jumps above the cursor and is never read.

    On 8bd5dbf4: 40 tasks, 13 pages, 39 read; the task that got a comment
    after the first page was on none of them."""
    async with _agent():
        ids = [
            (await _call("create_task", title=f"t{i}", description=f"{i} " + "\U0001f344" * 1_500))[
                "id"
            ]
            for i in range(40)
        ]
        page = await _call("work_digest", **_window_days())
        seen = {row["task_id"] for row in page["tasks"]}
        moved = [i for i in ids if i not in seen][-1]
        await _call("add_comment", task_id=moved, body="nuova attività")
        cursor = page.get("next_cursor")
        while cursor:
            page = await _call("work_digest", cursor=cursor, **_window_days())
            seen |= {row["task_id"] for row in page["tasks"]}
            cursor = page.get("next_cursor")
    assert moved in seen, f"{len(seen)} of {len(ids)} tasks read; the one that moved is missing"
