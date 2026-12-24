"""Machines, orders and stops bound to the operation registry (docs/adr/0121,
amendment of 2026-12-22).

Imported at the end of ``server.py``, like the other registry-bound tools.
The acts are a person's, so here each is a proposal they confirm; no
tool returns an order's instruction.
"""

from __future__ import annotations

from typing import Any

from mycelium_mcp.op_context import op_ctx
from mycelium_mcp.op_tools import bind_tool
from mycelium_mcp.server import mcp

TOOLS: dict[str, Any] = {
    name: bind_tool(mcp, op_ctx, op_id, name=name)
    for name, op_id in (
        ("agent_machines_list", "agents.machines"),
        ("agent_orders_list", "agents.orders"),
        ("agent_order_write", "agents.order_write"),
        ("agent_order_withdraw", "agents.order_withdraw"),
        ("agent_stops_list", "agents.stops"),
        ("agent_machine_stop", "agents.machine_stop"),
        ("agent_stop_all", "agents.stop_all"),
    )
}
