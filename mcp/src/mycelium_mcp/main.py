"""MCP entry point: `python -m mycelium_mcp.main` (stdio transport).

stdio authenticates as HTTP does, with an agent token, and with nothing else
(task 6568cd4d). The token is read once, when the process starts, from
``MYCELIUM_MCP_AGENT_TOKEN``, the variable the web app's connection snippet
sets; a process without a valid one does not start. Every call then runs as
that token (``server.acting_as``), authenticated again so that a revoked token
stops working on the next call, as on HTTP where each request authenticates,
behind the same scope gate as the HTTP gateway (``server.scope_refusal``). No
tool argument authenticates: ``token`` and ``org_id`` are not shown to the
client, and a call that passes a token is refused with what to do instead.

Until then stdio took a person's session token as the ``token`` argument of
every call. The model held it, and the web app accepted the same token as the
person's: a model confirmed its own proposals and did the person's acts over
REST (verification of task 6568cd4d, 200 on both).
"""

from __future__ import annotations

import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio

from mycelium_core.errors import AuthError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import agent_tokens as agent_tokens_svc
from mycelium_mcp.server import AUTH_PARAMS, _scope_permits, acting_as, mcp, scope_refusal
from mycelium_mcp.worker_arg import CallGuard, ListGuard, Registry

#: Where the stdio process finds its credential.
TOKEN_ENV = "MYCELIUM_MCP_AGENT_TOKEN"  # noqa: S105 (a variable name, not a secret)


def _refusal(code: MessageCode) -> dict[str, Any]:
    return {"error": {"code": code.value, "detail": str(AuthError(code)), "params": {}}}


async def authenticate(raw: str) -> agent_tokens_svc.AuthenticatedAgent:
    """The agent token ``raw`` stands for, or the reason it does not open
    stdio, readable by the person configuring the client."""
    if not agent_tokens_svc.is_agent_token(raw):
        # Empty, or a person's session token: the credential stdio took before.
        raise AuthError(MessageCode.AUTH_STDIO_AGENT_TOKEN)
    principal = await agent_tokens_svc.authenticate(raw)
    if principal is None:
        raise AuthError(MessageCode.AUTH_STDIO_AGENT_TOKEN_INVALID)
    return principal


def stdio_guard(raw: str) -> CallGuard:
    """The guard every stdio call runs in: the caller is the agent token
    ``raw``, authenticated on each call, and the scope gate answers first."""

    @asynccontextmanager
    async def guard(name: str, arguments: dict[str, Any]) -> AsyncIterator[dict[str, Any] | None]:
        if any(arguments.get(p) for p in AUTH_PARAMS):
            # A model passing a token, as stdio's tools used to ask, most
            # likely the person's: it never authenticates, and the refusal
            # says how to configure the client instead.
            yield _refusal(MessageCode.AUTH_STDIO_AGENT_TOKEN)
            return
        try:
            principal = await authenticate(raw)
        except AuthError as refused:
            yield _refusal(refused.code)
            return
        with acting_as(principal):
            yield scope_refusal(name, arguments)

    return guard


def stdio_listing(raw: str) -> ListGuard:
    """What ``tools/list`` shows the agent token ``raw``: the tools its scope
    permits, as the gateway's ``search_tools`` does, so stdio never offers a
    tool it would refuse. A token that no longer authenticates sees none."""

    async def listing(names: list[str]) -> set[str]:
        try:
            principal = await authenticate(raw)
        except AuthError:
            return set()
        with acting_as(principal):
            return {n for n in names if _scope_permits(n)}

    return listing


def stdio_surface(registry: Registry, raw: str) -> Registry:
    """``registry`` served over stdio as the agent token ``raw``."""
    registry.serve_guarded(stdio_guard(raw), listing=stdio_listing(raw), hidden=AUTH_PARAMS)
    return registry


async def _serve(raw: str) -> int:
    # One event loop for the check and the serving: the database engine
    # belongs to the loop that first used it.
    try:
        await authenticate(raw)
    except AuthError as refused:
        print(f"mycelium-mcp: {refused}", file=sys.stderr)
        return 2
    await stdio_surface(mcp, raw).run_stdio_async()
    return 0


def main() -> None:
    sys.exit(anyio.run(_serve, os.environ.get(TOKEN_ENV, "").strip()))


if __name__ == "__main__":
    main()
