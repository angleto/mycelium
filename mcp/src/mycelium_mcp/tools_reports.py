"""Problem reports with Mycelium on MCP (docs/adr/0130).

A session that meets a defect of Mycelium reports it from where it is, on
its person's behalf, and reads the replies; a session working the task a
report became answers the reporter from the task. Imported at the end of
``server.py``, like the other registry-bound tools.
"""

from __future__ import annotations

from typing import Any

from mycelium_mcp.op_context import op_ctx
from mycelium_mcp.op_tools import bind_tool
from mycelium_mcp.server import mcp

TOOLS: dict[str, Any] = {
    "report_availability": bind_tool(
        mcp, op_ctx, "reports.availability", name="report_availability"
    ),
    "report_problem": bind_tool(mcp, op_ctx, "reports.file", name="report_problem"),
    "my_reports": bind_tool(mcp, op_ctx, "reports.mine", name="my_reports"),
    "report_read": bind_tool(mcp, op_ctx, "reports.read", name="report_read"),
    "report_reply": bind_tool(mcp, op_ctx, "reports.reply", name="report_reply"),
    "task_report": bind_tool(mcp, op_ctx, "reports.for_task", name="task_report"),
    "report_answer": bind_tool(mcp, op_ctx, "reports.answer", name="report_answer"),
    "report_withdraw_question": bind_tool(
        mcp, op_ctx, "reports.withdraw_question", name="report_withdraw_question"
    ),
}
