"""The billing operations bound to the operation registry (docs/adr/0068).

Imported at the end of ``server.py``, like the other registry-bound tools.
The autonomous budget is the owner's (docs/adr/0109): the operation refuses
anyone else with ``economics.owner_only``. The model configuration is a
member's read (task 968ae858).
"""

from __future__ import annotations

from typing import Any

from mycelium_mcp.op_context import op_ctx
from mycelium_mcp.op_tools import bind_tool
from mycelium_mcp.server import mcp

TOOLS: dict[str, Any] = {
    "billing_autonomous_budget": bind_tool(
        mcp, op_ctx, "billing.autonomous_budget", name="billing_autonomous_budget"
    ),
    "billing_model_configuration": bind_tool(
        mcp, op_ctx, "billing.model_configuration", name="billing_model_configuration"
    ),
}
