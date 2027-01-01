"""A session with a connected remote MCP server, for a source adapter (docs/adr/0097).

Two HTTP clients, both over ``outbound_http.PublicOnlyTransport`` so every
request, including the URLs the server hands back, goes only to a checked
public address and never follows a redirect:

- the MCP client, which carries the connection's bearer, speaks the
  streamable HTTP transport through the ``mcp`` SDK's ``ClientSession``;
- the fetch client, which carries NO credential: data links and audio are
  presigned URLs on a storage host, and the server's bearer must not travel
  to a host that is not the server.

:class:`SourceNetwork` is the seam: production builds the transports itself;
a test passes a fake network and a fake resolver, and the address check in
between stays the production one.
"""

from __future__ import annotations

import asyncio
import datetime
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from mcp.types import TextContent

from mycelium_core.config import get_settings
from mycelium_core.outbound_http import (
    OutboundRefused,
    PublicOnlyTransport,
    Resolve,
    read_capped,
    sendable,
    system_resolve,
)
from mycelium_core.sources import SourceError

_USER_AGENT = "mycelium-sources/1"


@dataclass(frozen=True)
class SourceNetwork:
    """Where a source session's bytes go. ``inner=None`` is the real network."""

    inner: httpx.AsyncBaseTransport | None = None
    resolve: Resolve = field(default=system_resolve)

    def client(self, *, headers: Mapping[str, str] | None = None) -> httpx.AsyncClient:
        timeout = get_settings().source_sync_call_timeout_seconds
        return httpx.AsyncClient(
            transport=PublicOnlyTransport(self.inner, resolve=self.resolve),
            headers={"user-agent": _USER_AGENT, **(headers or {})},
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
            trust_env=False,
        )


class _Session:
    def __init__(
        self,
        mcp: ClientSession,
        fetcher: httpx.AsyncClient,
        tools: Mapping[str, Mapping[str, Any]],
    ) -> None:
        self._mcp = mcp
        self._fetcher = fetcher
        self.tools = tools

    async def call(self, name: str, arguments: Mapping[str, Any]) -> Any:
        timeout = datetime.timedelta(seconds=get_settings().source_sync_call_timeout_seconds)
        result = await self._mcp.call_tool(name, dict(arguments), read_timeout_seconds=timeout)
        text = next((c.text for c in result.content if isinstance(c, TextContent)), None)
        if result.isError:
            # The server's words, cut short: they are what says why.
            raise SourceError(f"{name} failed: {(text or 'no detail')[:300]}")
        if result.structuredContent is not None:
            return result.structuredContent
        if text is None:
            raise SourceError(f"{name} answered no text")
        try:
            return json.loads(text)
        except ValueError as exc:
            raise SourceError(f"{name} answered text that is not JSON") from exc

    async def fetch(self, url: str, *, max_bytes: int) -> bytes:
        try:
            async with self._fetcher.stream(
                "GET", sendable(url), headers={"accept-encoding": "identity"}
            ) as resp:
                if resp.status_code != 200:
                    # Never the URL: a presigned URL is a credential.
                    raise SourceError(f"a data link answered HTTP {resp.status_code}")
                return await read_capped(resp, max_bytes)
        except OutboundRefused as exc:
            raise SourceError(f"a data link was refused: {exc.reason}") from exc
        except httpx.HTTPError as exc:
            raise SourceError(f"a data link could not be read ({type(exc).__name__})") from exc

    @asynccontextmanager
    async def stream(self, url: str) -> AsyncIterator[AsyncIterator[bytes]]:
        """The body of ``url`` as chunks, for a file too large to hold."""
        try:
            async with self._fetcher.stream(
                "GET", sendable(url), headers={"accept-encoding": "identity"}
            ) as resp:
                if resp.status_code != 200:
                    raise SourceError(f"a file link answered HTTP {resp.status_code}")
                yield resp.aiter_raw()
        except OutboundRefused as exc:
            raise SourceError(f"a file link was refused: {exc.reason}") from exc
        except httpx.HTTPError as exc:
            raise SourceError(f"a file link could not be read ({type(exc).__name__})") from exc


@asynccontextmanager
async def open_session(
    server_url: str, access_token: str, *, network: SourceNetwork
) -> AsyncIterator[_Session]:
    """Initialise an MCP session with the server and list its tools."""
    mcp_http = network.client(headers={"authorization": f"Bearer {access_token}"})
    fetcher = network.client()
    try:
        async with (
            mcp_http,
            fetcher,
            streamable_http_client(server_url, http_client=mcp_http) as (read, write, _),
            ClientSession(read, write) as mcp,
        ):
            await mcp.initialize()
            listed = await mcp.list_tools()
            tools = {t.name: dict(t.inputSchema or {}) for t in listed.tools}
            yield _Session(mcp, fetcher, tools)
    except BaseExceptionGroup as group:
        # The SDK runs the transport in task groups, so an error (the
        # caller's included, thrown in at the ``yield``) arrives wrapped.
        # The caller handles the error itself, not the wrapper.
        raise _translate(_first(group)) from None
    except Exception as exc:
        raise _translate(exc) from None


def _first(group: BaseExceptionGroup) -> BaseException:
    for exc in group.exceptions:
        leaf = _first(exc) if isinstance(exc, BaseExceptionGroup) else exc
        if not isinstance(leaf, asyncio.CancelledError):
            return leaf
    return group


def _translate(exc: BaseException) -> BaseException:
    if isinstance(exc, OutboundRefused):
        out: BaseException = SourceError(f"the server was refused: {exc.reason}")
    elif isinstance(exc, httpx.HTTPError):
        out = SourceError(f"the server could not be reached ({type(exc).__name__})")
    elif isinstance(exc, McpError):
        out = SourceError(f"the server answered an error: {str(exc)[:300]}")
    else:
        return exc
    out.__cause__ = exc
    return out


__all__ = ["SourceNetwork", "open_session"]
