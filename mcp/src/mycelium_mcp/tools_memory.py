"""Memory MCP tools bound to the operation registry (ADR-0068).

Imported at the end of ``server.py``, like the knowledge graph's. Covers the
compact recall projection (task 53d0e70c), the reach of a memory and the texts
it has said (ADR-0123); the older memory tools are still hand-written in ``server.py``.
"""

from __future__ import annotations

from typing import Any

from mycelium_mcp import read_budget
from mycelium_mcp.op_context import op_ctx
from mycelium_mcp.op_tools import bind_tool
from mycelium_mcp.server import mcp


def _drop_none(value: Any) -> Any:
    """Recursively omit keys whose value is ``None`` while keeping empty lists
    (e.g. ``tags: []`` when requested explicitly), matching FastAPI's
    ``response_model_exclude_none=True`` and ``RecallEntry.to_dict()``."""
    if isinstance(value, dict):
        return {k: _drop_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_drop_none(v) for v in value]
    return value


def _recall(rows: Any) -> Any:
    # Each row composed within the recall's own budget (``read_budget.memories``),
    # so the answer's render charges it as it is rather than cutting it again.
    return [read_budget.Composed(row) for row in _drop_none(read_budget.memories(rows))]


TOOLS: dict[str, Any] = {
    "memory_exposures": bind_tool(mcp, op_ctx, "memory.exposures", name="memory_exposures"),
    "memory_history": bind_tool(mcp, op_ctx, "memory.history", name="memory_history"),
    "memory_recall": bind_tool(mcp, op_ctx, "memory.recall", name="memory_recall", present=_recall),
    "memory_reach_set": bind_tool(mcp, op_ctx, "memory.reach.set", name="memory_reach_set"),
}
