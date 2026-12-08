"""MCP entry point: `python -m mycelium_mcp.main` (stdio transport).

Only a person's session token opens this transport, and a model client holding
it chooses every call: the session is a model's (``human_stdio``, task
6568cd4d). The tools that need a credential of the model's own are refused to
it on every call, so they are not listed here (``tool_scopes.NEEDS_OWN_CREDENTIAL``);
an agent that needs them connects over HTTP at ``/mcp`` with an agent token.
"""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from mycelium_mcp.server import mcp
from mycelium_mcp.tool_scopes import NEEDS_OWN_CREDENTIAL


def stdio_surface(registry: FastMCP) -> FastMCP:
    """``registry`` without the tools a stdio caller is always refused."""
    for name in sorted(NEEDS_OWN_CREDENTIAL):
        registry.remove_tool(name)
    return registry


def main() -> None:
    stdio_surface(mcp).run()


if __name__ == "__main__":
    main()
