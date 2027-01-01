"""FastAPI app factory. Maps domain errors to HTTP codes and renders
messages via the i18n catalog (docs/adr/0017). No business logic here
(docs/adr/0001)."""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, cast
from urllib.parse import quote

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import get_redoc_html
from starlette.responses import HTMLResponse, JSONResponse, Response

from mycelium_api import correlation, route_scopes
from mycelium_api.deps import enforce_route_scope
from mycelium_api.invalid_request import invalid_request, refuse_broken_text
from mycelium_api.routers import (
    activity,
    actors,
    admin_sdi,
    admin_users,
    advisory,
    agent_runs,
    agent_self,
    agent_tokens,
    agents,
    ai_assistants,
    attachments,
    auth,
    billing,
    budgets,
    buildinfo,
    calendars,
    capabilities,
    connections,
    connector_webhooks,
    decisions,
    dependencies,
    device,
    dispatch,
    email,
    embedder_provider,
    executors,
    export,
    garden,
    ingest,
    invoices,
    issuer_api_keys,
    kg,
    llm_provider,
    lookup,
    mcp_connections,
    memory,
    memory_channels,
    methods,
    mfa,
    notes,
    notifications,
    oauth,
    oauth_consent,
    oauth_google,
    payment_connectors,
    public_invoices,
    received_invoices,
    report_intake,
    reports,
    schedule,
    search,
    sessions,
    tags,
    task_relations,
    tasks,
    telegram,
    time_tracking,
    today,
    webhook_endpoints,
    workflows,
    workspace,
    workspace_webhooks,
)
from mycelium_api.routers import (
    annotations as annotations_router,
)
from mycelium_api.step_keys import StepKeyRoute
from mycelium_core import process_logging
from mycelium_core.ai_providers import set_llm_override
from mycelium_core.build_identity import build_identity
from mycelium_core.config import Settings, get_settings
from mycelium_core.errors import (
    AuthError,
    ConflictError,
    DomainError,
    ForbiddenError,
    NotFoundError,
    PayloadTooLargeError,
    QuotaExceededError,
    UnprocessableError,
    jsonable_params,
)
from mycelium_core.i18n import DEFAULT_LOCALE, MessageCode, render
from mycelium_core.notification_channel import set_sender_override
from mycelium_core.oauth.production import startup_problems
from mycelium_core.readiness import not_ready_because
from mycelium_core.schema_revision import verify_schema_revision
from mycelium_core.services.mailer import build_system_mailer, set_mailer
from mycelium_core.services.notification_sender import build_notification_sender
from mycelium_core.unhandled import internal_error

_STATUS: dict[type[DomainError], int] = {
    AuthError: 401,
    ForbiddenError: 403,
    NotFoundError: 404,
    ConflictError: 409,
    UnprocessableError: 422,
    PayloadTooLargeError: 413,
    QuotaExceededError: 429,
    DomainError: 400,
}


def _locale(request: Request) -> str:
    raw = request.headers.get("accept-language", DEFAULT_LOCALE)
    return raw.split(",")[0].split("-")[0].strip().lower() or DEFAULT_LOCALE


def _error_body(request: Request, exc: DomainError) -> dict[str, Any]:
    """The envelope every surface reads: a stable ``code`` to branch on,
    localized ``detail`` for a person, the ``params`` that name what was
    violated, and the identifier that ties this answer to the log line.

    ``params`` is the half that used to be dropped here. The domain
    already computes it -- a stale-version conflict carries the version
    the caller should have presented -- and the MCP adapter has always
    emitted it, so a client on this side had to issue a blind extra read
    to learn what the server already knew, and could livelock doing it
    when someone was writing continuously. The params are coerced to
    JSON-safe scalars by the same helper the other adapter uses, so the
    two envelopes cannot drift.

    Nothing internal goes in: ``params`` holds domain values (an id, a
    version, a limit), never a schema name, a path or a stack."""
    body: dict[str, Any] = {
        "code": exc.code.value,
        "detail": render(exc.wording, _locale(request), **exc.params),
        "correlation_id": correlation.current(request),
    }
    params = jsonable_params(exc.params)
    if params:
        body["params"] = params
    return body


def _make_handler(
    status: int,
) -> Callable[[Request, Exception], Awaitable[Response]]:
    async def handler(request: Request, exc: Exception) -> Response:
        # Registered for the classes of ``_STATUS`` alone.
        body = _error_body(request, cast(DomainError, exc))
        return JSONResponse(
            status_code=status,
            content=body,
            headers={correlation.HEADER: body["correlation_id"]},
        )

    return handler


async def _unhandled(request: Request, exc: Exception) -> Response:
    """The fault that reached here is ours, and the caller gets the same
    envelope every other failure uses -- one error model, or a client
    ends up with a branch per surface.

    The rule is ``internal_error``'s, which the MCP surface answers with too:
    the internal detail goes to the LOG, under the identifier the caller is
    shown, and nothing about the exception goes into the response. Before
    this existed the caller got Starlette's bare "Internal Server Error" with
    nothing to quote, which is the failure that makes a user describe an
    error instead of reporting it."""
    correlation_id = correlation.current(request)
    body = internal_error(
        exc,
        correlation_id=correlation_id,
        log=logging.getLogger(__name__),
        # Not ``request.url``, which raises when it cannot be parsed: here that
        # leaves the caller with no envelope and the log without the fault.
        # Quoted, because the path arrives decoded and ``%0A`` in it would
        # write a line of the log.
        where=f"method={request.method} path={_logged_path(request)}",
    )
    return JSONResponse(status_code=500, content=body, headers={correlation.HEADER: correlation_id})


def _logged_path(request: Request) -> str:
    """The request's path for a line of the log, whatever the scope holds."""
    return quote(str(request.scope.get("path", "")), errors="backslashreplace")


class _ReadableUrl:
    """Refuse with 400 a request whose URL cannot be read, before a route or
    the MCP mount reads ``request.url``.

    Starlette makes that URL of the ``Host`` header and the request target and
    parses it when first read. The parse raises for a square bracket that is
    unbalanced or holds no IP literal, in the header (``[::g]``, ``[::1``) or in
    a target with no leading slash (``*]``), and the HTTP servers pass both on.
    The check is the read itself, so it refuses what would raise and nothing
    else. Raw ASGI, as the others here."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            request = Request(scope)
            try:
                _ = request.url.netloc
            except ValueError:
                refusal = DomainError(MessageCode.REQUEST_URL_UNREADABLE)
                answer = await _make_handler(400)(request, refusal)
                await answer(scope, receive, send)
                return
        await self.app(scope, receive, send)


class _McpExactPath:
    """Route ``/mcp`` to the MCP app itself rather than to a redirect.

    The MCP app is a Starlette ``Mount``, and a mount only matches BELOW its
    prefix: ``/mcp/`` and ``/mcp/anything``, never ``/mcp``. A request for
    the bare path therefore fell through to the router's trailing-slash
    redirect and was answered ``307 -> /mcp/``. That is the URL people paste
    into an MCP host, and several hosts do not follow a redirect on POST
    (they would have to resend the body), so the connection failed before
    authentication had even been attempted. Measured in production
    (2026-11-13) before this existed.

    Rewriting exactly ``/mcp`` to ``/mcp/`` before routing, rather than
    adding a route for it: the mount is then the single thing that serves
    MCP, with its own middleware and lifespan, and no second entry point can
    drift from it. Raw ASGI, so streaming responses are not buffered. Only
    the exact path is touched; ``/mcpx`` and ``/mcp/...`` pass unchanged."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") == "http" and scope.get("path") == "/mcp":
            scope = dict(scope)
            scope["path"] = "/mcp/"
            if scope.get("raw_path") is not None:
                scope["raw_path"] = b"/mcp/"
        await self.app(scope, receive, send)


def _make_lifespan(mcp_app: Any) -> Any:
    """Parent lifespan that ALSO drives the mounted MCP sub-app's
    lifespan. FastAPI/Starlette do NOT run a mounted app's lifespan
    automatically, so the MCP ``StreamableHTTPSessionManager.run()``
    (entered by ``streamable_http_app()``'s own lifespan) would never
    start — every POST /mcp then 500s with "Task group is not
    initialized. Make sure to use run()". We enter the sub-app's
    lifespan context here so its session-manager task group is live
    for the process lifetime.

    Lifespan events fire only under a real ASGI server (uvicorn) or a
    ``with TestClient(...)`` block; the unit suite drives the app via
    bare ``httpx.ASGITransport`` which doesn't emit lifespan, so the
    MCP task group simply isn't started in tests (no MCP HTTP test
    exercises it in-process). SMTP wiring stays as before."""

    @contextlib.asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        import asyncio
        import logging

        from mycelium_mcp.gateway import prewarm as prewarm_mcp_gateway

        settings = get_settings()
        process_logging.configure(settings.log_level)
        # Before anything is wired and before uvicorn serves: refuse to
        # come up against a schema this build does not expect, naming the
        # revision that is missing. A deploy that skipped the migrate step
        # otherwise starts, serves, and fails on whichever request first
        # touches the changed table.
        await verify_schema_revision()
        if settings.smtp_configured:
            set_mailer(build_system_mailer(settings))
        # Install the concrete notification sender (telegram over an email
        # fallback that uses the mailer wired just above). Without this,
        # get_sender() returns DefaultSender and EVERY reminder dispatch
        # fails. Unconditional and safe: in a dev/OSS deploy the email half
        # falls back to LogMailer and the telegram half fails per-item
        # until the bot is configured. Must run after set_mailer.
        _sender = build_notification_sender()
        set_sender_override(lambda: _sender)
        # Drive the mounted MCP app's lifespan (starts the streamable
        # HTTP session manager's task group).
        async with mcp_app.router.lifespan_context(mcp_app):
            # Warm the embedding index for the MCP search/describe/execute
            # gateway off the request path. Without this, the first
            # ``search_tools`` call after a roll pays the model load +
            # ~140-text encode inline (10-20s worst case), long enough
            # that the MCP client reports "connection lost". Fired as a
            # background task so a missing optional dep or a slow load
            # never blocks app boot or the readiness probe.
            async def _prewarm() -> None:
                try:
                    await prewarm_mcp_gateway()
                except Exception:  # pragma: no cover - defensive
                    logging.getLogger(__name__).exception(
                        "mcp gateway prewarm failed; first search_tools will pay the cost"
                    )
                # The cross-encoder is loaded HERE or not at all: a request
                # never loads it (114.6 s and ~2.7 GiB on the production node,
                # task 03cdf674). Until this finishes, or if it fails, every
                # rerank request is answered with ``unavailable`` and the
                # normal ranking, which is the degradation it should be.
                if settings.reranker_enabled:
                    from mycelium_core.reranker import LocalReranker, get_reranker

                    provider = get_reranker()
                    if isinstance(provider, LocalReranker):
                        try:
                            await provider.prewarm()
                        except Exception:  # pragma: no cover - defensive
                            logging.getLogger(__name__).exception(
                                "reranker prewarm failed; rerank requests report unavailable"
                            )

            # Keep a reference so the task is not garbage-collected
            # while it runs (asyncio holds only weakrefs to tasks).
            prewarm_task = asyncio.create_task(_prewarm())
            try:
                yield
            finally:
                prewarm_task.cancel()
                # Clear any LLM override a test installed while the app
                # ran, so it cannot outlive the lifespan across reloads
                # and in CI.
                set_llm_override(None)

    return _lifespan


def _report_oauth_production_gaps(settings: Settings) -> None:
    """Say, once at startup, when the open OAuth strategies are switched off
    or the opt-out is refused, and why (``mycelium_core.oauth.production``).
    Errors, not warnings: MCP hosts that register themselves cannot connect
    until it is fixed."""
    for problem in startup_problems(settings):
        logging.getLogger("mycelium.oauth").error(problem)


def create_app() -> FastAPI:
    from mycelium_mcp.server_http import make_mcp_app

    mcp_app = make_mcp_app()
    _report_oauth_production_gaps(get_settings())
    app = FastAPI(
        title="Mycelium API",
        version=build_identity().version,
        lifespan=_make_lifespan(mcp_app),
        # App-level dependency: runs before every route's own dependencies, so
        # a scoped assistant is confined to the routes its scope covers on THIS
        # surface too. Without it the MCP per-tool gate is bypassable by simply
        # not speaking MCP -- same token, ungated transport (task c19f2f63,
        # enabler B). No-op for human sessions, bare tokens and capability
        # tokens.
        dependencies=[Depends(enforce_route_scope), Depends(refuse_broken_text)],
    )
    # Every route of the app, its own included, applies an executor's step
    # key once (task 3aa8edfe, step_keys); the routers declare the same class.
    app.router.route_class = StepKeyRoute

    @app.get("/healthz", tags=["meta"])
    async def healthz() -> dict[str, str]:
        # Liveness and startup only: answers from the process and touches
        # nothing, because the remedy for a failing liveness probe is a
        # restart and a restart cannot fix a dependency. Readiness is
        # ``/readyz`` and is a different question.
        return {"status": "ok"}

    @app.get("/readyz", tags=["meta"])
    async def readyz() -> Response:
        # Readiness: can this process serve right now. 503 takes the pod
        # out of rotation without killing it, which is the correct remedy
        # for a dependency that is down.
        dependency = await not_ready_because()
        if dependency is None:
            return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "not-ready", "dependency": dependency}, status_code=503)

    @app.get("/apidocs", include_in_schema=False)
    async def apidocs() -> HTMLResponse:
        # Human-facing REST API reference (ReDoc over the auto-generated
        # OpenAPI -- zero maintenance, always in sync with the routes). A
        # RELATIVE ``openapi_url`` so the page works behind the ``/api`` reverse
        # proxy (which strips the prefix) without ``root_path`` (which would
        # perturb the OAuth metadata URLs): at ``/api/apidocs`` the browser
        # resolves ``openapi.json`` to ``/api/openapi.json`` -> backend
        # ``/openapi.json``. Linked from the SPA "About this build" panel.
        return get_redoc_html(openapi_url="openapi.json", title="Mycelium API")

    for exc_type, status in _STATUS.items():
        app.add_exception_handler(exc_type, _make_handler(status))
    app.add_exception_handler(RequestValidationError, invalid_request)
    app.add_exception_handler(Exception, _unhandled)

    app.add_middleware(_McpExactPath)
    app.add_middleware(_ReadableUrl)
    # Outermost of the user middleware, so the identifier exists before
    # anything else can fail and every response carries it back. Raw
    # ASGI: a BaseHTTPMiddleware would buffer the streaming endpoints.
    # Around ``_McpExactPath`` too, which goes on with a copy of the scope: set
    # on the copy, the identifier was not the one ``_unhandled`` logged for
    # ``/mcp`` (task bc8fb35b).
    app.add_middleware(correlation.CorrelationMiddleware)

    # Cross-origin SPA (production serves the SPA and the API on
    # different hosts: mycelium.xeno.garden vs api.mycelium.xeno.garden). Enabled
    # only when origins are configured (MYCELIUM_CORS_ORIGINS).
    origins = get_settings().cors_origin_list
    if origins:
        if "*" in origins:
            # A wildcard origin WITH credentials is spec-violating and would also
            # cover the machine-to-machine /api/v1 and /mcp surfaces. Fail fast at
            # startup rather than ship an exploitable CORS config (task 19b7e874).
            raise RuntimeError(
                "MYCELIUM_CORS_ORIGINS must list explicit origins, not '*' "
                "(credentialled CORS cannot use a wildcard)."
            )
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
            # Response headers are not readable cross-origin unless they
            # are named here. Without this the SPA can see the identifier
            # in a same-origin deploy and not in a split one, which is the
            # deployment this block exists for.
            expose_headers=[correlation.HEADER],
        )

    app.include_router(auth.router)
    # The device authorization grant, how a browser extension
    # connects. Its own module rather than more of auth.py: two
    # of its five routes are unauthenticated on purpose, and that
    # is worth being able to see in one file.
    app.include_router(device.router)
    app.include_router(admin_users.router)
    app.include_router(admin_sdi.router)
    app.include_router(mfa.router)
    app.include_router(workspace.router)
    app.include_router(tags.router)
    app.include_router(tasks.router)
    app.include_router(activity.router)
    app.include_router(annotations_router.router)
    app.include_router(workflows.router)
    app.include_router(dependencies.router)
    app.include_router(task_relations.router)
    app.include_router(calendars.router)
    app.include_router(schedule.router)
    app.include_router(executors.router)
    app.include_router(agent_runs.router)
    app.include_router(agent_self.router)
    app.include_router(agent_tokens.router)
    app.include_router(ai_assistants.router)
    app.include_router(actors.router)
    # OAuth shim (#48). The /api-prefixed router carries the
    # authorize + token endpoints; the well-known one mounts at the
    # host root so MCP clients fetch metadata from
    # /.well-known/oauth-* (RFC 8414 / 9728). The latter is included
    # on the SAME FastAPI app — see the api_prefix("") below for
    # why nginx must proxy /.well-known/oauth-* to the backend.
    app.include_router(oauth.oauth_router)
    app.include_router(oauth.well_known_router)
    # The person's half of the public-client flow (consent, hand-registered
    # clients), HUMAN_ONLY and in the SPA's schema, unlike the client half.
    app.include_router(oauth_consent.router)
    app.include_router(dispatch.router)
    app.include_router(time_tracking.router)
    app.include_router(budgets.router)
    app.include_router(advisory.router)
    app.include_router(email.router)
    app.include_router(billing.router)
    app.include_router(llm_provider.router)
    app.include_router(embedder_provider.router)
    app.include_router(memory.router)
    app.include_router(memory_channels.router)
    app.include_router(search.router)
    app.include_router(lookup.router)
    app.include_router(notes.router)
    app.include_router(garden.router)
    app.include_router(kg.router)
    app.include_router(connections.router)
    app.include_router(sessions.router)
    app.include_router(agents.router)
    app.include_router(methods.router)
    app.include_router(today.router)
    app.include_router(decisions.router)
    app.include_router(attachments.router)
    app.include_router(capabilities.router)
    app.include_router(invoices.router)
    app.include_router(ingest.router)
    app.include_router(mcp_connections.router)
    app.include_router(issuer_api_keys.router)
    app.include_router(webhook_endpoints.router)
    app.include_router(workspace_webhooks.router)
    app.include_router(payment_connectors.router)
    app.include_router(connector_webhooks.router)
    app.include_router(public_invoices.router)
    app.include_router(received_invoices.router)
    app.include_router(notifications.router)
    app.include_router(reports.router)
    app.include_router(reports.admin_router)
    app.include_router(reports.sources_router)
    app.include_router(report_intake.router)
    app.include_router(oauth_google.router)
    app.include_router(telegram.router)
    app.include_router(buildinfo.router)
    app.include_router(export.router)
    # Routes bound to a registry operation take their scope from it
    # (ADR-0068); written now that every route is mounted at its final path.
    route_scopes.bind_operations(app)

    # MCP streamable-http transport — same process, same DB, same
    # ingress. Authenticated by Authorization: Bearer mycelium_at_…; the
    # middleware in mycelium_mcp.server_http resolves the principal via
    # the SECURITY DEFINER authenticate_agent_token (migration 0059)
    # and publishes it into a ContextVar that ``_tenant`` inside every
    # @mcp.tool short-circuits on. URL becomes /mcp at the public
    # ingress (mycelium.xeno.garden/mcp); behind nginx the SPA's same-origin
    # routing already covers /api/, the deploy adds a /mcp/ proxy.
    # Mount the SAME mcp_app instance whose lifespan _make_lifespan
    # drives — mounting a fresh one would leave the session manager
    # uninitialised again.
    app.mount("/mcp", mcp_app)
    return app
