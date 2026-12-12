"""MCP entry point: `python -m mycelium_mcp.main`, the stdio transport.

The process a model's client starts is a bridge, and nothing else (task
6568cd4d, docs/adr/0117). It reads two values from its environment, the
server's MCP registry address (``MYCELIUM_MCP_URL``) and an agent token
(``MYCELIUM_MCP_AGENT_TOKEN``), and forwards every JSON-RPC message it reads
on stdin to that address, with the token as its bearer, writing the server's
answer to stdout. The server authenticates the token on every request, puts
the scope gate before every tool, lists only the tools that scope permits and
tells the client only of those (``server_http.RegistryView``): the same
gate, the same ``acting_as`` and the same tools as the HTTP gateway, one
implementation of each.

Until then this process called the services in-process, so it ran with the
database credential in its environment, and a model with raw SQL set
``app.current_actor_kind`` to ``human_api``, decided its own proposal and
wrote the person's act directly (second verification of 6568cd4d). Here it
imports nothing that reaches the database, and it refuses to start when its
environment carries a database credential: the person who copied one into
the client's configuration hears where it must not be, instead of a model
finding it there.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import anyio
import httpx
from mcp.server.stdio import stdio_server
from mcp.shared.message import SessionMessage
from mcp.types import ErrorData, JSONRPCError, JSONRPCMessage, JSONRPCRequest

from mycelium_core.agent_token_form import is_agent_token
from mycelium_core.errors import AuthError
from mycelium_core.i18n import MessageCode, render

#: Where the process finds its credential.
TOKEN_ENV = "MYCELIUM_MCP_AGENT_TOKEN"  # noqa: S105 (a variable name, not a secret)
#: Where it finds the server: the address of its MCP registry endpoint,
#: ``<origin>/mcp/registry``, as the web app's snippet writes it.
URL_ENV = "MYCELIUM_MCP_URL"

#: Variables that hold a database credential in this repository's own
#: configuration (``mycelium_core.config``, the Makefile, the test database)
#: or in libpq's. A credential under another name is caught by its value.
_DB_NAMES = frozenset({"MYCELIUM_DB_APP_PASSWORD", "DATABASE_URL", "PGPASSWORD"})
_DB_PREFIXES = ("MYCELIUM_DATABASE_URL",)
#: A PostgreSQL URL that carries a password, whatever variable holds it.
_DB_URL_WITH_PASSWORD = re.compile(r"^postgres(?:ql)?(?:\+\w+)?://[^/@:\s]+:[^/@\s]+@", re.I)

#: The read deadline of one forwarded call. The server answers a call in one
#: response, no stream, and the slowest measured is a search that loads its
#: index on a cold server (10-20 s, ``gateway.prewarm``): five minutes is the
#: SDK client's own default, kept so the bridge does not cut a slow call the
#: server would have answered.
_TIMEOUT = httpx.Timeout(30.0, read=300.0)

#: The JSON-RPC code of a refusal the bridge reports for the server.
_REFUSED = -32001


def database_credentials(env: Mapping[str, str]) -> list[str]:
    """The names of the variables in ``env`` that hold a database credential."""
    return sorted(
        name
        for name, value in env.items()
        if name in _DB_NAMES
        or name.startswith(_DB_PREFIXES)
        or _DB_URL_WITH_PASSWORD.match(value.strip())
    )


def env_file_credentials(directory: Path) -> list[str]:
    """The names in ``directory/.env`` that hold a database credential.

    The bridge itself reads no ``.env``; the file matters because a model
    started in the same directory reads it, so a checkout holding one puts
    the credential within the model's reach however this process starts."""
    path = directory / ".env"
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return []
    pairs: dict[str, str] = {}
    for line in lines:
        name, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and name and not name.startswith("#"):
            pairs[name.strip()] = value.strip().strip("'\"")
    return database_credentials(pairs)


def authenticate(raw: str) -> str:
    """The credential this process presents, or the reason it does not
    start, readable by the person configuring the client.

    Only an agent token is presented: a person's session or refresh token is
    refused here, before it is sent anywhere. Whether the agent token is
    known, live and unrevoked the server decides, on every request."""
    if not is_agent_token(raw):
        raise AuthError(MessageCode.AUTH_STDIO_AGENT_TOKEN)
    return raw


def _server_said(response: httpx.Response) -> str:
    """What the server wrote about a refusal, as it wrote it."""
    try:
        body = response.json()
    except ValueError:
        return response.text.strip() or response.reason_phrase
    if isinstance(body, dict) and isinstance(body.get("error"), str):
        return str(body["error"])
    return json.dumps(body)


def _refusal(response: httpx.Response, url: str) -> tuple[MessageCode, str]:
    """A refusal of the server's, in the words the person reads: what to do,
    then what the server said."""
    said = _server_said(response)
    if response.status_code == 401:
        return MessageCode.AUTH_STDIO_AGENT_TOKEN_INVALID, (
            f"{render(MessageCode.AUTH_STDIO_AGENT_TOKEN_INVALID)} ({said})"
        )
    reason = f"HTTP {response.status_code}: {said}"
    return MessageCode.AUTH_STDIO_UNREACHABLE, render(
        MessageCode.AUTH_STDIO_UNREACHABLE, url=url, reason=reason
    )


def _error(request_id: Any, code: MessageCode, detail: str) -> JSONRPCMessage:
    return JSONRPCMessage(
        JSONRPCError(
            jsonrpc="2.0",
            id=request_id,
            error=ErrorData(code=_REFUSED, message=detail, data={"code": code.value}),
        )
    )


class Bridge:
    """One MCP client's connection to the server's registry endpoint."""

    def __init__(self, url: str, token: str, client: httpx.AsyncClient) -> None:
        self.url = url
        self.client = client
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }

    async def post(self, message: JSONRPCMessage) -> httpx.Response:
        return await self.client.post(
            self.url,
            content=message.model_dump_json(by_alias=True, exclude_none=True),
            headers=self.headers,
        )

    async def check(self) -> str | None:
        """Why the server will not serve this process, or None. A ``ping``
        before the client is answered, so a wrong address or a revoked token
        stops the process with what to do, rather than failing the client's
        first call."""
        probe = JSONRPCMessage(JSONRPCRequest(jsonrpc="2.0", id=0, method="ping"))
        try:
            response = await self.post(probe)
        except httpx.HTTPError as exc:
            return render(MessageCode.AUTH_STDIO_UNREACHABLE, url=self.url, reason=exc)
        if response.status_code != 200:
            return _refusal(response, self.url)[1]
        return None

    async def forward(self, message: JSONRPCMessage) -> JSONRPCMessage | None:
        """The server's answer to ``message``: None for a notification. A
        request whose HTTP exchange failed is answered with a JSON-RPC error
        carrying what the server said, so the client is not left waiting."""
        root = message.root
        request_id = root.id if isinstance(root, JSONRPCRequest) else None
        try:
            response = await self.post(message)
        except httpx.HTTPError as exc:
            if request_id is None:
                return None
            detail = render(MessageCode.AUTH_STDIO_UNREACHABLE, url=self.url, reason=exc)
            return _error(request_id, MessageCode.AUTH_STDIO_UNREACHABLE, detail)
        if request_id is None or response.status_code == 202:
            return None
        if response.status_code != 200:
            return _error(request_id, *_refusal(response, self.url))
        answer = JSONRPCMessage.model_validate_json(response.content)
        if isinstance(root, JSONRPCRequest) and root.method == "initialize":
            # Every later request names the version the server agreed, as
            # the streamable HTTP transport asks.
            result: Any = getattr(answer.root, "result", None)
            if isinstance(result, dict) and isinstance(result.get("protocolVersion"), str):
                self.headers["mcp-protocol-version"] = result["protocolVersion"]
        return answer


async def _relay(bridge: Bridge) -> None:
    # The writer is closed once every call is answered, which is what ends
    # the transport's own writer when the client closes stdin.
    async with stdio_server() as (read, write), write, anyio.create_task_group() as tg:

        async def one(message: JSONRPCMessage) -> None:
            answer = await bridge.forward(message)
            if answer is not None:
                await write.send(SessionMessage(answer))

        async for item in read:
            if isinstance(item, Exception):
                # A line that is not JSON-RPC has no id to answer: it is said
                # where the person configuring the client looks.
                print(f"mycelium-mcp: {item}", file=sys.stderr)
                continue
            # Concurrently: a client may send a call before the last one is
            # answered, and JSON-RPC matches the answers by id.
            tg.start_soon(one, item.message)


async def serve(env: Mapping[str, str], directory: Path | None = None) -> int:
    """Bridge stdin and stdout to the server ``env`` names, or say why not
    and return the exit status. ``directory`` is where the client started
    it, the working directory by default."""
    held = database_credentials(env)
    if held:
        refused = render(MessageCode.AUTH_STDIO_DATABASE_CREDENTIAL, names=", ".join(held))
        print(f"mycelium-mcp: {refused}", file=sys.stderr)
        return 2
    where = directory or Path.cwd()
    in_file = env_file_credentials(where)
    if in_file:
        refused = render(
            MessageCode.AUTH_STDIO_DATABASE_ENV_FILE,
            names=", ".join(in_file),
            path=str(where / ".env"),
        )
        print(f"mycelium-mcp: {refused}", file=sys.stderr)
        return 2
    url = env.get(URL_ENV, "").strip()
    if not url:
        print(f"mycelium-mcp: {render(MessageCode.AUTH_STDIO_URL)}", file=sys.stderr)
        return 2
    try:
        token = authenticate(env.get(TOKEN_ENV, "").strip())
    except AuthError as refused_token:
        print(f"mycelium-mcp: {refused_token}", file=sys.stderr)
        return 2
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        bridge = Bridge(url, token, client)
        problem = await bridge.check()
        if problem is not None:
            print(f"mycelium-mcp: {problem}", file=sys.stderr)
            return 2
        await _relay(bridge)
    return 0


def main() -> None:
    sys.exit(anyio.run(serve, dict(os.environ)))


if __name__ == "__main__":
    main()
