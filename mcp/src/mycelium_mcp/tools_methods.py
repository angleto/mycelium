"""A person's methods bound to the operation registry (task b2b4f38b).

Imported at the end of ``server.py``, like the other registry-bound tools.
Which release the person's sessions receive is the person's to decide: those
two acts are proposals, beside the others (``tools_person_acts``).
"""

from __future__ import annotations

from typing import Any

from mycelium_mcp.op_context import op_ctx
from mycelium_mcp.op_tools import bind_tool
from mycelium_mcp.server import mcp

TOOLS: dict[str, Any] = {
    name: bind_tool(mcp, op_ctx, op_id, name=name)
    for name, op_id in (
        ("agent_setup", "methods.agent_setup"),
        ("methods_budget_get", "methods.budget_get"),
        ("methods_active", "methods.active"),
        ("methods_releases_list", "methods.releases"),
        ("methods_diff", "methods.diff"),
        ("methods_release_build", "methods.build_grant"),
        ("notes_export_capability", "methods.export_grant"),
    )
}
