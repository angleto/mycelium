"""HTTP transport for the MCP server.

Serves two surfaces behind one bearer middleware:

- ``/mcp``: the dynamic-toolset *gateway* (``mycelium_mcp.gateway.gateway``,
  three meta-tools) rather than the full ~140-tool registry, so the
  ``tools/list`` payload an OAuth client carries drops from ~21k to ~1k
  tokens. The concrete tools stay on ``mycelium_mcp.server.mcp`` and are
  dispatched by ``execute_tool``. See ``gateway.py`` for the rationale.
- ``/mcp/registry``: the registry itself (:class:`RegistryView`), every tool
  by name, for the stdio bridge (``mycelium_mcp.main``, docs/adr/0117). The
  bridge runs in the process a model's client starts, which holds no database
  credential; every call it forwards is served here, behind the same gate.

It wraps the gateway in a streamable-http Starlette app + a Bearer
middleware that authenticates each request via the SECURITY DEFINER
``authenticate_agent_token`` function (migration 0059) and publishes
the resolved principal into ``_PRINCIPAL`` so the tools'
``_tenant`` context picks it up without re-decoding.

Mounted under ``/mcp`` inside the existing mycelium_api FastAPI app
(``api/src/mycelium_api/app.py``): same process, same DB pool, same
ingress. There is no separate K8s Service or pod — the MCP and REST
surfaces are co-equal adapters over ``mycelium_core`` (docs/adr/0001).

Auth flow per request:
1. Read ``Authorization: Bearer <mycelium_at_…>``; reject 401 if absent.
   Every 401 carries ``WWW-Authenticate: Bearer resource_metadata=…`` so an
   OAuth-capable client can discover how to obtain a token.
2. ``agent_tokens.authenticate(raw)`` → ``AuthenticatedAgent`` or None.
   The SECURITY DEFINER function already enforces token expiry,
   revocation, and the bound assistant's ``is_active`` flag.
3. Bind ``(user_id, org_id)`` into ``_PRINCIPAL`` for the duration of
   the request. ``_tenant`` inside every ``@mcp.tool()`` short-circuits
   on the ctxvar — bearer args on the tool become tolerated empties.

The per-assistant scope list (``AuthenticatedAgent.assistant_scope``) is
published into ``_PRINCIPAL_SCOPE`` and enforced per tool by the gateway gate
(``server._scope_permits`` / ``tool_scopes``; task c19f2f63, enabler B). A bare
agent token carries no scope list: it holds every scope key, and it is still an
agent, so no tool reserved to a person reaches it (task f34a0292).

The transport runs STATELESS (``stateless_http=True`` in ``make_mcp_app``): the
scope is re-read from the bearer on every request rather than frozen into a
long-lived session task at ``initialize``. See ``make_mcp_app`` for why.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.lowlevel import Server
from mcp.server.models import InitializationOptions
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import PARSE_ERROR, ErrorData, JSONRPCError, Tool
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mycelium_core import public_origin
from mycelium_core.errors import AuthError
from mycelium_core.i18n import MessageCode, render
from mycelium_core.services import agent_tokens as agent_tokens_svc
from mycelium_core.storable_text import TextFault, read_json
from mycelium_mcp.arg_shape import refusal_text
from mycelium_mcp.gateway import gateway
from mycelium_mcp.server import (
    AUTH_PARAMS,
    _scope_permits,
    acting_as,
    registry_instructions,
    scope_refusal,
)
from mycelium_mcp.server import mcp as _registry
from mycelium_mcp.unexpected import shielded
from mycelium_mcp.worker_arg import Registry

#: Where the registry is served, below the ``/mcp`` mount.
REGISTRY_PATH = "/registry"


def _unauthorized(request: Request, message: str) -> JSONResponse:
    """A 401 that tells the client where to start OAuth.

    RFC 9728 §5.1 and the MCP authorization specification: the challenge
    names the protected-resource metadata URL, which names the
    authorization server, which names the registration, authorization and
    token endpoints. A client that gets a bare 401 has to guess the first
    URL, and several do not guess -- they stop. Built from the same issuer
    the metadata itself is built from (``public_origin``), so the URL the
    header names is the one that answers."""
    iss = public_origin.issuer(
        request.headers, scheme=request.url.scheme, netloc=request.url.netloc
    )
    challenge = public_origin.bearer_challenge(iss)
    return JSONResponse(
        {"error": message}, status_code=401, headers={"WWW-Authenticate": challenge}
    )


class _BearerAuthMiddleware:
    """Resolve ``Authorization: Bearer mycelium_at_…`` to an
    ``AuthenticatedAgent`` and publish the principal into ``_PRINCIPAL``
    for the duration of the request. The session manager and the tool
    dispatch start their tasks from this one, so the ContextVar is visible
    all the way to ``_tenant`` inside the @mcp.tool body.

    Raw ASGI, not ``BaseHTTPMiddleware``. The latter runs the app in a
    separate task and reads its response back through a stream; when the
    app ends a streamed exchange without that stream yielding a response
    start, it raises "No response returned." and the client gets a 500.
    Driving the official MCP SDK client against a real server hit exactly
    that on ``POST /mcp`` in 2 runs out of 6 (2026-11-13). A raw middleware
    passes ``send`` through untouched, so there is no second stream to lose
    the response in, and streamed responses are not buffered either."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        try:
            # The read ``_unauthorized`` makes for the 401, made once, before
            # the token is looked at.
            _ = request.url.netloc
        except ValueError:
            await JSONResponse(
                {"error": render(MessageCode.REQUEST_URL_UNREADABLE)}, status_code=400
            )(scope, receive, send)
            return
        header = request.headers.get("authorization", "")
        refusal: str | None = None
        principal = None
        if not header or not header.lower().startswith("bearer "):
            refusal = "Missing or malformed Authorization header"
        else:
            raw = header.split(" ", 1)[1].strip()
            if not agent_tokens_svc.is_agent_token(raw):
                refusal = "Bearer is not a Mycelium agent token"
            else:
                principal = await agent_tokens_svc.authenticate(raw)
                if principal is None:
                    refusal = "Unknown / revoked / expired token"
        if refusal is not None or principal is None:
            await _unauthorized(request, refusal or "Unauthorized")(scope, receive, send)
            return
        # The caller and its scope, which the gateway gate enforces per tool
        # (task c19f2f63, enabler B); the same publication stdio makes per call.
        with acting_as(principal):
            await self.app(scope, receive, send)


class _NoStandaloneStream:
    """Answer ``GET`` with 405: this gateway offers no server-to-client stream.

    A streamable-http client opens ``GET /mcp`` to receive messages the
    server sends on its own; the transport lets a server that sends none
    answer 405 instead, and the client then simply does not hold a stream.
    This gateway is stateless and pure request/response (see
    ``make_mcp_app``), so the stream the SDK would serve carries nothing,
    ever. Held open, it was idle long enough for the production load
    balancer to cut it after 10 seconds, and Claude Code counted each cut as
    a dropped connection: it reconnected about every 33 seconds, and when a
    reconnection met a network blip (a laptop waking, DNS not up yet) it
    gave up and the server stayed down until reconnected by hand (measured
    on 2026-11-17: 2578 reconnections in one session's log).

    Inside the bearer middleware, so an unauthenticated ``GET`` still gets
    the 401 that points a client at sign-in."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] == "GET":
            await JSONResponse(
                {"error": "This server sends no messages of its own; use POST."},
                status_code=405,
                headers={"Allow": "POST"},
            )(scope, receive, send)
            return
        await self.app(scope, receive, send)


class _ReadableMessage:
    """Answer 400 to a ``POST`` whose body cannot be read as JSON, or holds half
    of a surrogate pair anywhere, before the SDK reads it.

    The SDK (mcp 1.27.1) catches ``JSONDecodeError`` and no other error of the
    parser. Measured on 80610c399, at both doors: bytes that are not UTF-8 were
    answered 500 with the codec's own words, and so were a message nested too
    deep and a number of 5,000 digits, each with the parser's. Half a pair in the
    message's ``id`` or in the name of the tool, which the SDK writes back and
    nothing can encode, was answered 500 by the registry and by the gateway 200
    with an empty stream.

    A zero (``"\\u0000"``) goes through: JSON carries it both ways, and the tool
    that is given one says which argument holds it (``arg_shape.read_values``),
    which an agent can correct and a 400 would not tell it.

    Inside the bearer middleware, so a caller nobody knows gets the 401 and has
    nothing parsed. The answer has the SDK's shape for a message it cannot read,
    the ``id`` included: there is none to repeat."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        body = await Request(scope, receive).body()
        why: str | None = None
        try:
            _, fault = read_json(body)
        except ValueError:
            why = "the body cannot be read as JSON"
        else:
            if fault is TextFault.surrogate:
                why = fault.value
        if why is not None:
            error = JSONRPCError(
                jsonrpc="2.0",
                id="server-error",
                error=ErrorData(code=PARSE_ERROR, message=f"Parse error: {why}"),
            )
            await JSONResponse(error.model_dump(exclude_none=True), status_code=400)(
                scope, receive, send
            )
            return
        given = False

        async def again() -> Message:
            nonlocal given
            if given:
                return await receive()
            given = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, again, send)


class RegistryView(Server):
    """The tool registry served to an authenticated agent token: what the
    stdio process served in-process until docs/adr/0117, served here.

    The bearer middleware has published the caller (``acting_as``) before a
    message reaches this server, as for the gateway. On that caller:

    - ``tools/list`` shows the tools its scope permits, without the
      arguments the transport injects (``token``, ``org_id``);
    - every call meets the gateway's scope gate first (``scope_refusal``),
      and a call that passes a token is refused with what to configure;
    - ``initialize`` tells it only of tools it may call
      (``registry_instructions``): the transport is stateless, so the
      options are built for each request, in the request's context.

    A view over the registry rather than the registry served directly: the
    registry is also what the gateway's ``execute_tool`` and the test suite
    call, ungated, with a caller they publish themselves."""

    def __init__(self, registry: Registry) -> None:
        super().__init__("mycelium")
        self._registry = registry
        # The SDK leaves this decorator factory unannotated (mcp 1.27.1).
        self.list_tools()(self._list)  # type: ignore[no-untyped-call]
        self.call_tool(validate_input=False)(self._call)

    def create_initialization_options(
        self,
        notification_options: Any = None,
        experimental_capabilities: dict[str, dict[str, Any]] | None = None,
    ) -> InitializationOptions:
        options = super().create_initialization_options(
            notification_options, experimental_capabilities
        )
        return options.model_copy(update={"instructions": registry_instructions(_scope_permits)})

    async def _list(self) -> list[Tool]:
        with shielded("tools/list"):
            tools = await self._registry.list_tools()
            return [
                t.model_copy(update={"inputSchema": _without_auth(t.inputSchema)})
                for t in tools
                if _scope_permits(t.name)
            ]

    async def _call(self, name: str, arguments: dict[str, Any]) -> Any:
        with shielded(f"tool={name!r}", arguments):
            return await self._gated(name, arguments)

    async def _gated(self, name: str, arguments: dict[str, Any]) -> Any:
        if any(arguments.get(p) for p in AUTH_PARAMS):
            # A model passing a token, as stdio's tools used to ask, most
            # likely the person's: it never authenticates, and the refusal
            # says how to configure the client instead.
            refused = AuthError(MessageCode.AUTH_STDIO_AGENT_TOKEN)
            return {"error": {"code": refused.code.value, "detail": str(refused), "params": {}}}
        refusal = scope_refusal(name, arguments)
        if refusal is not None:
            return refusal
        # The keys against the schema ``_list`` publishes, without the pair this
        # transport injects; after the scope gate, because the refusal lists
        # what the tool takes (``arg_shape``, task 675955a7).
        refusal = self._registry.argument_refusal(name, arguments, injected=AUTH_PARAMS)
        if refusal is not None:
            raise ToolError(refusal_text(refusal))
        injected = {p: "" for p in AUTH_PARAMS if p in self._registry.declares(name)}
        return await self._registry.call_tool(name, {**arguments, **injected})


def _without_auth(schema: dict[str, Any]) -> dict[str, Any]:
    out = dict(schema)
    out["properties"] = {
        k: v for k, v in schema.get("properties", {}).items() if k not in AUTH_PARAMS
    }
    if "required" in schema:
        out["required"] = [r for r in schema["required"] if r not in AUTH_PARAMS]
    return out


class _Endpoint:
    """A session manager as a Starlette route's ASGI endpoint."""

    def __init__(self, manager: StreamableHTTPSessionManager) -> None:
        self.manager = manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.manager.handle_request(scope, receive, send)


def make_mcp_app() -> Starlette:
    """Build the streamable-http Starlette app + bearer auth middleware.
    Re-invoking returns a fresh app sharing the same FastMCP instance and
    tool registry, with a session manager of its own that its lifespan
    runs."""
    from mcp.server.transport_security import TransportSecuritySettings

    # Inner FastMCP route at '/' so when this app is mounted at '/mcp'
    # in the FastAPI parent, the public URL is just '/mcp' (otherwise
    # the default '/mcp' route would compose to '/mcp/mcp').
    gateway.settings.streamable_http_path = "/"
    # Disable the SDK's DNS-rebinding Host/Origin guard. FastMCP
    # auto-enables it (with allowed_hosts = localhost-only) because the
    # instance's default host is 127.0.0.1; behind nginx the public
    # Host is mycelium.xeno.garden and the Origin is the MCP client
    # (claude.ai, Cursor, ...), so the localhost allowlist returns
    # 421 Misdirected Request on every call. DNS rebinding is a
    # localhost-server threat (a malicious page reaching a loopback
    # MCP); for a public HTTPS server the real gate is the
    # ``mycelium_at_`` bearer + the nginx Host routing, both already in
    # place. Setting an explicit (disabled) policy overrides the
    # auto-enabled localhost one.
    gateway.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    )
    # Stateless transport (task c19f2f63, enabler B). In stateful mode the SDK
    # starts ONE long-lived per-session task at ``initialize`` and anyio copies
    # the caller's context into it, so ``_PRINCIPAL`` / ``_PRINCIPAL_SCOPE`` are
    # frozen for the session's whole life (sessions never expire) and the
    # Mcp-Session-Id becomes unbound ambient authority (a leaked id replays the
    # frozen principal). Stateless starts a FRESH per-REQUEST task instead, so
    # each request runs with the scope the bearer middleware just published for
    # THAT token -- the scope can never outlive a revocation, and there is no
    # session id to replay. The gateway is pure request/response (no progress /
    # sampling / elicitation / server-initiated notifications), so statelessness
    # costs nothing; the streamable-http session was only ever a scope-freeze
    # and a replay surface here. The REST surface already authenticates per
    # request; this brings MCP in line.
    gateway.settings.stateless_http = True
    # One session manager per app, and the app's lifespan runs that one. The
    # SDK builds the manager once per FastMCP instance and its lifespan runs
    # whichever the instance holds, and a manager runs once only: a second
    # app in the same process (the API's mounted one and a test's own, in one
    # pytest run) entered the lifespan of a manager already run, and failed
    # depending on which test came first.
    gateway._session_manager = None
    app = gateway.streamable_http_app()
    manager = gateway.session_manager
    # The registry for the stdio bridge, stateless for the same reason as the
    # gateway, and answering in JSON: a registry tool is request and response
    # (none reports progress or asks the client anything), so a stream would
    # carry one message, and the bridge forwards one JSON answer per call.
    # A manager of its own per app, as the gateway's.
    registry_manager = StreamableHTTPSessionManager(
        app=RegistryView(_registry),
        json_response=True,
        stateless=True,
        security_settings=gateway.settings.transport_security,
    )
    app.router.routes.append(Route(REGISTRY_PATH, endpoint=_Endpoint(registry_manager)))

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(manager.run())
            await stack.enter_async_context(registry_manager.run())
            yield

    app.router.lifespan_context = lifespan
    # Starlette wraps the last one added outermost: bearer auth runs first.
    app.add_middleware(_ReadableMessage)
    app.add_middleware(_NoStandaloneStream)
    app.add_middleware(_BearerAuthMiddleware)
    return app


__all__ = ["REGISTRY_PATH", "RegistryView", "make_mcp_app"]
