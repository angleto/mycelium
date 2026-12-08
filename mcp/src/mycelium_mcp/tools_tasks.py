"""The task's MCP tools bound to the operation registry (ADR-0068).

Imported at the end of ``server.py``, like the garden's and the note's. The
pins: ``pin_task`` / ``unpin_task`` keep a task at hand for the person the
credential acts for; ``list_tasks(pinned=true)`` reads them back.
``set_task_verifier`` names who checks a task's work (docs/adr/0102).
``task_checks`` and ``check_escape_rates`` read the record of verification
(docs/adr/0103). ``task_escalations``, ``escalate_task``,
``resolve_escalation``, ``set_task_budget`` and ``set_escalation_threshold``
return a task to a person as a decision, and ``tasks_waiting_for_person``
lists every task waiting for one (docs/adr/0104). ``task_decide`` is a
person's decision that a set of tasks is not to be done, which
``task_decisions`` reads back and an agent cites to close one, in the round
the person decided in, until a person revokes it (``task_revoke_decision``;
docs/adr/0102). And ``work_digest``:
what happened on a client's or project's tasks in a window.
"""

from __future__ import annotations

from typing import Any

from mycelium_mcp.op_context import op_ctx
from mycelium_mcp.op_tools import bind_tool
from mycelium_mcp.read_budget import Mark, TextKind
from mycelium_mcp.server import mcp

TOOLS: dict[str, Any] = {
    "pin_task": bind_tool(mcp, op_ctx, "tasks.pin", name="pin_task"),
    "unpin_task": bind_tool(mcp, op_ctx, "tasks.unpin", name="unpin_task"),
    "set_task_verifier": bind_tool(mcp, op_ctx, "tasks.set_verifier", name="set_task_verifier"),
    "task_checks": bind_tool(mcp, op_ctx, "tasks.checks", name="task_checks"),
    "check_escape_rates": bind_tool(mcp, op_ctx, "tasks.escape_rates", name="check_escape_rates"),
    "task_escalations": bind_tool(mcp, op_ctx, "tasks.escalations", name="task_escalations"),
    "tasks_waiting_for_person": bind_tool(
        mcp, op_ctx, "tasks.waiting_for_person", name="tasks_waiting_for_person"
    ),
    "task_decide": bind_tool(mcp, op_ctx, "tasks.decide", name="task_decide"),
    "task_decisions": bind_tool(mcp, op_ctx, "tasks.decisions", name="task_decisions"),
    "task_revoke_decision": bind_tool(
        mcp, op_ctx, "tasks.revoke_decision", name="task_revoke_decision"
    ),
    "escalate_task": bind_tool(mcp, op_ctx, "tasks.escalate", name="escalate_task"),
    "resolve_escalation": bind_tool(
        mcp, op_ctx, "tasks.resolve_escalation", name="resolve_escalation"
    ),
    "set_task_budget": bind_tool(mcp, op_ctx, "tasks.set_budget", name="set_task_budget"),
    "set_escalation_threshold": bind_tool(
        mcp, op_ctx, "tasks.set_escalation_threshold", name="set_escalation_threshold"
    ),
    # Lean: an event carries a dozen optional fields and most are empty on
    # any one kind (a comment has no duration, a time entry no reply_to).
    #
    # Every description and every comment of the window, in full, used to
    # come back whole: 513,059 bytes for one task with a 124 kB description
    # and three comments as long (2026-12-08). They are spent from the read
    # budget in the order the answer lists them, and each cut one carries a
    # cursor ``read_text`` continues. An event's text is a comment's body or
    # a time entry's memo, told apart by which id the event carries.
    "work_digest": bind_tool(
        mcp,
        op_ctx,
        "tasks.work_digest",
        name="work_digest",
        lean_answer=True,
        texts=(
            Mark(("tasks", "*", "description"), kind=TextKind.task, ref="task_id"),
            Mark(("tasks", "*", "events", "*", "text"), kind=TextKind.comment, ref="comment_id"),
            Mark(("tasks", "*", "events", "*", "text"), kind=TextKind.memo, ref="entry_id"),
        ),
    ),
}
