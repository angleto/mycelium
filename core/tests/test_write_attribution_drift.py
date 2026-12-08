"""Every door through which a model writes accepts the worker (task
06283377, docs/adr/0115).

The worker is accepted once per surface: the MCP registry's ``tool``
decorator (``worker_arg.Registry``) gives it to every write tool, and the
REST tenant dependencies read ``X-Mycelium-Worker``. What could go wrong
later is a door that bypasses those: a tool registered around the
decorator, a route that opens its tenant session some other way. These
tests read the doors from what serves them, the published MCP schemas and
the routed OpenAPI, and fail on a new one that does not take the worker.
They do not read a list written by hand.

What decides "write" is what the tool declares, not this file: a bound
tool's operation kind, a hand-written tool's scope (a read only when every
key that satisfies it is a ``:read`` key). Every domain is checked, which
is wider than tasks, comments, notes and memory.

Observed failing on the code before this change (integrate-2.6-b at
324e11ad), run against it on 2026-12-09: 220 write tools did not publish
``worker_id`` (nine declared one of their own: the possession and timer
verbs, ``set_task_state``, ``escalate_task``, ``worker_close``), and 342
tenant write routes did not take the header. The read-tool test passes on
both: it is the boundary.
"""

from __future__ import annotations

from typing import Any

from mycelium_api.app import create_app
from mycelium_core import operations as ops
from mycelium_mcp import tool_scopes
from mycelium_mcp.op_tools import TOOL_OPERATIONS
from mycelium_mcp.server import mcp
from mycelium_mcp.worker_arg import WORKER_ARG, WORKER_DOC

_WRITE_METHODS = frozenset({"post", "put", "patch", "delete"})


def _declared_write(name: str) -> bool:
    if name in TOOL_OPERATIONS:
        return ops.get(TOOL_OPERATIONS[name]).kind is not ops.Kind.READ
    dynamic = tool_scopes.DYNAMIC_TOOL_SCOPES.get(name)
    if dynamic is not None:
        keys: frozenset[str] = dynamic[1]
    else:
        required = tool_scopes.required_keys(name)
        if required is None:
            return False
        keys = required
    return any(not k.endswith(":read") for k in keys)


async def test_every_write_tool_publishes_the_worker() -> None:
    tools = await mcp.list_tools()
    writes = [t for t in tools if _declared_write(t.name)]
    # Instrument check: the predicate finds the writes it must find, so an
    # empty list cannot pass for a covered surface.
    names = {t.name for t in writes}
    assert {"update_task", "add_comment", "create_note", "memory_write"} <= names
    assert "list_tasks" not in names and "memory_search" not in names
    missing = sorted(
        t.name for t in writes if WORKER_ARG not in (t.inputSchema.get("properties") or {})
    )
    assert missing == [], f"write tools that do not take {WORKER_ARG}: {missing}"


async def test_a_read_tool_is_not_given_it() -> None:
    """The argument costs schema on every tool that has it; a read records
    nothing, so it has no use for one. A read that declares a ``worker_id``
    of its own (``task_leases_list``, a filter) is not the registry's."""
    tools = await mcp.list_tools()
    given = sorted(
        t.name
        for t in tools
        if not _declared_write(t.name)
        and ((t.inputSchema.get("properties") or {}).get(WORKER_ARG) or {}).get("description")
        == WORKER_DOC
    )
    assert given == []


def _header_params(op: dict[str, Any]) -> set[str]:
    return {p["name"].lower() for p in op.get("parameters", []) if p.get("in") == "header"}


def test_every_tenant_write_route_takes_the_worker_header() -> None:
    schema = create_app().openapi()
    tenant_writes: list[str] = []
    missing: list[str] = []
    for path, item in schema["paths"].items():
        for method, op in item.items():
            if method not in _WRITE_METHODS:
                continue
            headers = _header_params(op)
            # A route that opens a workspace's session for a bearer: the
            # doors a model's credential reaches.
            if "x-workspace-id" not in headers:
                continue
            tenant_writes.append(f"{method.upper()} {path}")
            if "x-mycelium-worker" not in headers:
                missing.append(f"{method.upper()} {path}")
    assert any(r.startswith("PATCH /tasks/") for r in tenant_writes), tenant_writes[:5]
    assert missing == [], f"tenant write routes without X-Mycelium-Worker: {missing}"
