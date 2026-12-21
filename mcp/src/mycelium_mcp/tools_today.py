"""Oggi bound to the operation registry (task dae41bb8): the same answer
GET /today gives, for an agent reading on the person's behalf.

Imported at the end of ``server.py``, like the other registry-bound tools.
"""

from __future__ import annotations

from typing import Any

from mycelium_mcp.op_context import op_ctx
from mycelium_mcp.op_tools import bind_tool
from mycelium_mcp.server import mcp

TOOLS: dict[str, Any] = {
    "today": bind_tool(mcp, op_ctx, "attention.today", name="today"),
}
