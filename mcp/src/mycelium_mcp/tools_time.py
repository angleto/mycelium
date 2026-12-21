"""Pausing and resuming a timer, bound to the operation registry
(docs/adr/0083).

Imported at the end of ``server.py``, like the other registry-bound tools.
Starting and stopping stay hand-written in ``server.py``: they answer the
richer entry the time readers show. A person pauses their own timer; an
agent passes the ``worker_id`` it works as and pauses that worker's timer
only. Correcting and deleting an entry are a person's and are proposed
(``tools_person_acts``).
"""

from __future__ import annotations

from typing import Any

from mycelium_mcp.op_context import op_ctx
from mycelium_mcp.op_tools import bind_tool
from mycelium_mcp.server import mcp

TOOLS: dict[str, Any] = {
    "pause_timer": bind_tool(mcp, op_ctx, "time.timer.pause", name="pause_timer"),
    "resume_timer": bind_tool(mcp, op_ctx, "time.timer.resume", name="resume_timer"),
}
