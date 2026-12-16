"""Memory MCP tools bound to the operation registry (ADR-0068).

Imported at the end of ``server.py``, like the knowledge graph's. For now
the reach of a memory (ADR-0123); the older memory tools are still
hand-written in ``server.py``.
"""

from __future__ import annotations

from typing import Any

from mycelium_mcp.op_context import op_ctx
from mycelium_mcp.op_tools import bind_tool
from mycelium_mcp.server import mcp

TOOLS: dict[str, Any] = {
    "memory_reach_set": bind_tool(mcp, op_ctx, "memory.reach.set", name="memory_reach_set"),
}
