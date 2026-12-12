"""Cross-package test helpers (importable from any tests/ tree).

Pytest's rootdir is the workspace root (where ``pyproject.toml`` lives)
and gets added to ``sys.path`` automatically, so tests in
``api/tests/``, ``core/tests/``, ``mcp/tests/`` can ``from
tests_helpers import ...`` without any conftest gymnastics.

Kept intentionally minimal --- only the helpers that two or more test
packages would otherwise duplicate.
"""

from __future__ import annotations

import asyncio
import contextlib
import json as _json
import secrets
import socket
import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import httpx
import uvicorn
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.mcp_scopes import SCOPE_CATALOG
from mycelium_core.models.ai_assistant import AiAssistant, AssistantRuntime
from mycelium_core.models.identity import Identity
from mycelium_core.services import agent_tokens as agent_tokens_svc
from mycelium_mcp.server import _PRINCIPAL, _PRINCIPAL_SCOPE, acting_as

# A fully-capable NON-DANGER assistant (every read + every write) for tests that
# need a writable agent. Deliberately DECOUPLED from the product DEFAULT_SCOPES,
# which is reads-only since the taxonomy review (task c19f2f63): tests want a
# working assistant, not the least-privilege default, so the two must not move
# together. Pass an explicit ``scope`` to seed a narrower one.
_TEST_CAPABLE_SCOPES: tuple[str, ...] = tuple(
    s.key for s in SCOPE_CATALOG if s.category != "danger"
)


async def seed_ai_assistant_identity(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    label: str = "agent",
    scope: Sequence[str] | None = None,
    runtime: AssistantRuntime = AssistantRuntime.internal,
) -> Identity:
    """Insert an ``AiAssistant`` and return its mirrored ``Identity``.

    The identity row is materialised by the migration-0085 after-insert
    trigger, conditional on the assistant carrying a non-empty handle
    --- so we mint a unique handle inline rather than going through
    ``ai_assistants_svc.create_assistant`` (which is owner-gated and
    also mints an agent_token we don't need here).

    ``scope`` ``None`` seeds ``_TEST_CAPABLE_SCOPES`` (every non-danger key, so
    the seeded agent can read AND write), NOT the product ``DEFAULT_SCOPES``
    (reads-only since the taxonomy review): tests want a working assistant, and
    decoupling keeps a policy change from silently breaking every write test.
    An empty list is a deliberate deny-all assistant; the model treats ``[]`` as
    "no scopes", matching the gate's fail-closed default. Pass an explicit subset
    to seed a narrowly-scoped assistant.

    Tests that exercise the scheduler / dispatch agent paths use the
    returned identity as ``assignee_id`` so the task is unambiguously
    routed to the llm_agent pool under the "default assignee = creator"
    rule (the human-only fallback would otherwise auto-assign the task
    to the calling user).

    ``runtime`` defaults to ``internal``, which is the OPPOSITE of the
    product default. That is deliberate and it is the point of the
    parameter: the column's server default is ``external``, and an
    external assistant is by definition not routed to the llm pool, so
    inheriting it here would leave every existing scheduler/dispatch
    test asserting the reverse of what it was written to assert -- and
    passing. Tests that want the external half say so explicitly."""
    handle = f"{label}-{uuid.uuid4().hex[:8]}"
    eff_scope = list(_TEST_CAPABLE_SCOPES) if scope is None else list(scope)
    assistant = AiAssistant(
        org_id=org_id,
        user_id=user_id,
        label=label,
        handle=handle,
        scope=eff_scope,
        is_active=True,
        runtime=runtime,
    )
    session.add(assistant)
    await session.flush()
    identity = (
        await session.execute(
            select(Identity).where(
                Identity.org_id == org_id,
                Identity.ai_assistant_id == assistant.id,
            )
        )
    ).scalar_one()
    return identity


def streamed_response(
    status_code: int,
    *,
    content: bytes = b"",
    json: object = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """An ``httpx.Response`` for a ``MockTransport`` that behaves like one off
    the network: its body is an unread stream of the RAW bytes, readable with
    ``aiter_raw``. ``httpx.Response(content=...)`` is not that -- it is
    already read, and its ``content`` is decoded -- so a fake built with it
    cannot exercise code that must count bytes on the wire (the client
    metadata document fetcher reads raw for exactly that reason)."""
    out_headers = dict(headers or {})
    if json is not None:
        content = _json.dumps(json).encode()
        out_headers.setdefault("Content-Type", "application/json")
    return httpx.Response(status_code, headers=out_headers, stream=httpx.ByteStream(content))


def random_ula48() -> str:
    """A random IPv6 /48 prefix under fd00::/8 (unique local addresses), e.g.
    ``fd3a:91c2:7e04``. The OAuth open endpoints count callers per /48
    (``mycelium_core.oauth.origin``), so a test client given its own /48 has
    its own budget, and a suite can run any number of times on one database
    without one run spending the next one's."""
    a, b, c = secrets.randbelow(0xFF), secrets.randbelow(0xFFFF), secrets.randbelow(0xFFFF)
    return f"fd{a:02x}:{b:x}:{c:x}"


#: The worker ``stdio_agent`` opened for each agent token it minted, by token.
_STDIO_WORKERS: dict[uuid.UUID, uuid.UUID] = {}


@asynccontextmanager
async def as_agent(raw: str) -> AsyncIterator[None]:
    """Call MCP tools the way an agent token reaches them, on either
    transport: authenticated, with the principal and its scope list
    published (``server.acting_as``) for the duration of the block. The
    tools read them, never their ``token`` argument.

    The worker the calls name by default is this token's own, the one
    ``stdio_agent`` opened for it, or none: a worker belongs to the token
    that opened it, and another token's would be refused as not found."""
    from mycelium_mcp.worker_arg import _WORKER

    principal = await agent_tokens_svc.authenticate(raw)
    if principal is None:
        raise RuntimeError("the agent token did not authenticate")
    worker = _WORKER.set(_STDIO_WORKERS.get(principal.token_id))
    try:
        with acting_as(principal):
            yield
    finally:
        _WORKER.reset(worker)


async def stdio_agent(
    person_token: str,
    org_id: str | uuid.UUID,
    *,
    scope: Sequence[str] | None = None,
) -> str:
    """Stand, for the rest of the calling test, for a model on stdio working
    for the person whose session ``person_token`` is, in ``org_id``: return
    the raw agent token the stdio process would read from
    ``MYCELIUM_MCP_AGENT_TOKEN``, and publish what the server publishes for
    each call the process forwards (the principal and its scope,
    docs/adr/0117) and what such a model names on each write (a worker it
    opened, docs/adr/0115).

    ``scope`` None mints a bare token, which holds every scope key, the
    access a person's session token gave stdio until task 6568cd4d; a list
    binds the token to an assistant granted exactly those keys.

    Published with ``ContextVar.set`` in the caller's task, so it lasts until
    the test's task ends and reaches no other test. A test with two persons
    switches with ``as_agent``."""
    from mycelium_core.db import tenant_session
    from mycelium_core.models.membership import Role
    from mycelium_core.security import decode_token
    from mycelium_mcp.worker_arg import _WORKER

    user_id = uuid.UUID(str(decode_token(person_token)["sub"]))
    org = uuid.UUID(str(org_id))
    async with tenant_session(str(org), str(user_id), actor_kind="human_api") as s:
        assistant_id = None
        if scope is not None:
            identity = await seed_ai_assistant_identity(
                s, org_id=org, user_id=user_id, label="stdio", scope=scope
            )
            assistant_id = identity.ai_assistant_id
        minted = await agent_tokens_svc.mint(
            s,
            org_id=org,
            actor_id=user_id,
            name=f"stdio-{uuid.uuid4().hex[:8]}",
            assistant_id=assistant_id,
            minimum_role=Role.guest,
        )
    principal = await agent_tokens_svc.authenticate(minted.raw)
    if principal is None:
        raise RuntimeError("the agent token did not authenticate")
    _PRINCIPAL.set((principal.user_id, principal.org_id, principal.token_id))
    _PRINCIPAL_SCOPE.set(principal.assistant_scope)
    worker = await open_agent_worker(org, user_id, principal.token_id)
    _STDIO_WORKERS[principal.token_id] = worker
    _WORKER.set(worker)
    return minted.raw


async def open_agent_worker(
    org_id: uuid.UUID, user_id: uuid.UUID, token_id: uuid.UUID
) -> uuid.UUID:
    """Open a worker as the agent token ``token_id``, the way a session of
    that token does before it writes (``worker_open``), and return its id.

    A model with a credential of its own writes on a task only as a worker
    it opened (docs/adr/0115): a test that plays such a model passes this id
    to ``tenant_session(worker_id=...)``, to a tool's ``worker_id`` or to
    the ``X-Mycelium-Worker`` header, as the model would."""
    from mycelium_core.db import tenant_session
    from mycelium_core.services import agent_workers as workers_svc

    async with tenant_session(
        str(org_id), str(user_id), actor_kind="mcp_token", actor_subject_id=str(token_id)
    ) as s:
        worker = await workers_svc.open_worker(s, org_id=org_id, actor_id=user_id)
    return worker.id


async def host_worker(
    session: AsyncSession, org_id: uuid.UUID, user_id: uuid.UUID, kind: str, key: str
) -> uuid.UUID:
    """Mint, in ``session``, the worker the server mints for an execution it
    hosts (``agent_workers.mint_hosted``): ``kind`` is ``agent_run`` (``key``
    the run's id) or ``telegram_turn`` (the turn's key). A test that plays a
    dispatched run or a Telegram turn by opening its session by hand does
    what the host does at the start of one, since such a model writes on a
    task only as that worker (docs/adr/0115)."""
    from mycelium_core.services import agent_workers as workers_svc

    worker = await workers_svc.mint_hosted(
        session, org_id=org_id, actor_id=user_id, kind=kind, key=key
    )
    return worker.id


@contextmanager
def a_run_nothing_started() -> Iterator[None]:
    """The conditions under which a dispatched run nothing started (no
    ``start_run``, so no principal and no worker minted for it) writes on a
    task: with the rule that asks a model for a worker off, the rollback
    docs/adr/0115 names, which is also how such a move from before migration
    0079 is on record. Minting it a hosted worker instead (:func:`host_worker`)
    plays a run the server cannot produce, a hosted worker acting for
    nobody, and since the record of a move names the worker of the call
    that run's move is no longer one nobody can be named for (verification
    of task 06283377)."""
    from mycelium_core.config import get_settings

    settings = get_settings()
    rule = settings.task_lease_required_for_agents
    settings.task_lease_required_for_agents = False
    try:
        yield
    finally:
        settings.task_lease_required_for_agents = rule


def hosted_kind(actor_kind: str | None) -> str | None:
    """The hosted-worker kind of a session's actor kind, or None when the
    server does not host such a caller."""
    return {"agent_run": "agent_run", "human_telegram": "telegram_turn"}.get(actor_kind or "")


# ----- a real server, for what only a client sees ----------------------------


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class InProcessServer(uvicorn.Server):
    """A uvicorn server that leaves the process's signal handlers alone.

    ``Server.serve`` installs its own SIGINT and SIGTERM handlers, bound
    methods of the server, for as long as it runs. That is right for a
    server that owns its process and wrong for one a test starts and stops:
    the handlers are the process's, so a Ctrl-C during the test goes to the
    server instead of pytest, and other code that inspects them takes this
    short-lived server for the process's own.

    sse-starlette does exactly that, and it is what hung this file. The MCP
    transport answers a POST with its EventSourceResponse, and its shutdown
    watcher finds the uvicorn server through the SIGTERM handler, keeps it,
    and when it sees that server stop sets ``AppStatus.should_exit`` for the
    whole process, for good. In production that happens once, at shutdown.
    Here a server stops at the end of every test, and when the watcher saw
    it, every SSE reply after it in the process ended at once, empty: the
    client got 200, a truncated body, and an ``initialize`` that never
    returned, because the SDK client swallows the read error and delivers
    nothing. Measured on 2026-11-18 with a probe at each server start: the
    flag was True when the hung test started in 2 runs out of 3, and False in
    every run that passed. It also outlived the file: a later in-process SSE
    test (test_oauth_public_clients) failed after it 4 runs out of 5.

    Resetting the flag around each server did not hold: the watcher kept the
    stopped server and set the flag again on its next poll, after the reset.
    With no handler installed the watcher finds no server at all, so nothing
    ever sets the flag.
    """

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


@asynccontextmanager
async def live_api() -> AsyncIterator[str]:
    """The API on uvicorn at a free loopback port, its MCP mount's lifespan
    running: yields its origin. For a client in another process, the stdio
    bridge first (``mycelium_mcp.main``), which reaches the server only over
    HTTP. Same loop and same database as the test."""
    from starlette.routing import Mount

    from mycelium_api.app import create_app

    app = create_app()
    mount = next(r for r in app.routes if isinstance(r, Mount) and r.path == "/mcp")
    port = free_port()
    server = InProcessServer(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            lifespan="off",
            log_level="warning",
            # No websocket stack: importing it raises a deprecation warning
            # the suite treats as an error.
            ws="none",
        )
    )
    async with mount.app.router.lifespan_context(mount.app):  # type: ignore[attr-defined]
        task = asyncio.create_task(server.serve())
        try:
            for _ in range(600):
                if server.started or task.done():
                    break
                await asyncio.sleep(0.05)
            if task.done():
                task.result()  # surface why uvicorn stopped
            if not server.started:
                raise RuntimeError("uvicorn did not start")
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            await task


def stdio_params(raw: str, origin: str) -> Any:
    """How a client starts the stdio bridge for the agent token ``raw``
    against the server at ``origin`` (``live_api``): the two values it reads,
    and nothing of this test's environment, which holds the database
    credential the bridge refuses (docs/adr/0117). The client adds the
    system's own variables (``PATH``, ``HOME``)."""
    import sys

    from mcp import StdioServerParameters

    from mycelium_mcp.main import TOKEN_ENV, URL_ENV
    from mycelium_mcp.server_http import REGISTRY_PATH

    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "mycelium_mcp.main"],
        env={TOKEN_ENV: raw, URL_ENV: f"{origin}/mcp{REGISTRY_PATH}"},
    )


class SoftwareAuthenticator:
    """A WebAuthn authenticator in software (docs/adr/0112): an ES256 key made
    in the test, answering ``navigator.credentials.create`` and ``.get`` the
    way a platform authenticator does, so the server's verification runs on
    real signatures. CBOR and COSE are the ``fido2`` library's.

    ``counter``: the signature counter it starts from; ``step`` how much
    each assertion moves it (0 is an authenticator that keeps none, as many
    synced passkeys). ``uv`` and ``origin`` per call let a test send what a
    real authenticator would not: an assertion without user verification,
    or a client data origin of another site."""

    def __init__(self, *, counter: int = 0, step: int = 0) -> None:
        from cryptography.hazmat.primitives.asymmetric import ec

        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = secrets.token_bytes(16)
        self.counter = counter
        self.step = step

    @staticmethod
    def _flags(*, uv: bool, attested: bool = False) -> Any:
        from fido2.webauthn import AuthenticatorData

        f = AuthenticatorData.FLAG.UP
        if uv:
            f |= AuthenticatorData.FLAG.UV
        if attested:
            f |= AuthenticatorData.FLAG.AT
        return f

    def create(
        self, options: dict[str, Any], *, origin: str = "http://localhost:5173", uv: bool = True
    ) -> dict[str, Any]:
        """The credential ``navigator.credentials.create`` returns, as the
        web app sends it (base64url)."""
        import hashlib

        from fido2.cose import ES256
        from fido2.utils import websafe_decode, websafe_encode
        from fido2.webauthn import (
            Aaguid,
            AttestationObject,
            AttestedCredentialData,
            AuthenticatorData,
            CollectedClientData,
        )

        public = ES256.from_cryptography_key(self.key.public_key())
        data = AttestedCredentialData.create(Aaguid(bytes(16)), self.credential_id, public)
        auth = AuthenticatorData.create(
            hashlib.sha256(options["rp"]["id"].encode()).digest(),
            self._flags(uv=uv, attested=True),
            self.counter,
            data,
        )
        client = CollectedClientData.create(
            type="webauthn.create", challenge=websafe_decode(options["challenge"]), origin=origin
        )
        cid = websafe_encode(self.credential_id)
        return {
            "id": cid,
            "rawId": cid,
            "type": "public-key",
            "response": {
                "clientDataJSON": websafe_encode(client),
                "attestationObject": websafe_encode(AttestationObject.create("none", auth, {})),
            },
        }

    def get(
        self,
        options: dict[str, Any],
        *,
        origin: str = "http://localhost:5173",
        uv: bool = True,
        counter: int | None = None,
    ) -> dict[str, Any]:
        """The assertion ``navigator.credentials.get`` returns over the
        options' challenge, as the web app sends it (base64url)."""
        import hashlib

        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from fido2.utils import websafe_decode, websafe_encode
        from fido2.webauthn import AuthenticatorData, CollectedClientData

        if counter is None:
            self.counter += self.step
            counter = self.counter
        auth = AuthenticatorData.create(
            hashlib.sha256(options["rpId"].encode()).digest(), self._flags(uv=uv), counter
        )
        client = CollectedClientData.create(
            type="webauthn.get", challenge=websafe_decode(options["challenge"]), origin=origin
        )
        signature = self.key.sign(bytes(auth) + client.hash, ec.ECDSA(hashes.SHA256()))
        cid = websafe_encode(self.credential_id)
        return {
            "id": cid,
            "rawId": cid,
            "type": "public-key",
            "response": {
                "clientDataJSON": websafe_encode(client),
                "authenticatorData": websafe_encode(auth),
                "signature": websafe_encode(signature),
            },
        }


async def register_passkey(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    password: str,
    authenticator: SoftwareAuthenticator | None = None,
    *,
    approver: SoftwareAuthenticator | None = None,
) -> SoftwareAuthenticator:
    """Register a passkey for the session in ``headers``, as the web app's
    settings page does (password, then the authenticator's credential). A
    second one is approved with ``approver``, a passkey the person holds."""
    authenticator = authenticator or SoftwareAuthenticator()
    r = await stepped_up(
        client,
        headers,
        approver,
        "POST",
        "/passkeys/begin",
        json={"password": password},
    )
    if r.status_code != 200:
        raise RuntimeError(f"passkey begin refused: {r.status_code} {r.text}")
    begun = r.json()
    r = await client.post(
        "/passkeys",
        headers=headers,
        json={
            "challenge_id": begun["challenge_id"],
            "name": "test key",
            "credential": authenticator.create(begun["options"]),
        },
    )
    if r.status_code != 201:
        raise RuntimeError(f"passkey registration refused: {r.status_code} {r.text}")
    return authenticator


async def stepped_up(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    authenticator: SoftwareAuthenticator | None,
    method: str,
    url: str,
    **kwargs: Any,
) -> httpx.Response:
    """Send a request as the web app does: if the server holds it for the
    person's passkey (``step_up.required``), sign the act with
    ``authenticator``, approve it and send the same request again, once.
    Without an authenticator the refusal is returned as it came."""
    request = client.build_request(method, url, headers=headers, **kwargs)
    r = await client.send(request)
    if authenticator is None or r.status_code != 403:
        return r
    body = r.json()
    if body.get("code") != "step_up.required":
        return r
    params = body["params"]
    ok = await client.post(
        f"/step-up/{params['step_up_id']}/approve",
        headers=headers,
        json={"assertion": authenticator.get(params["options"])},
    )
    if ok.status_code != 204:
        return ok
    again = client.build_request(
        method,
        url,
        headers={**headers, "X-Mycelium-Step-Up": params["step_up_id"]},
        content=request.content,
    )
    for name in ("content-type",):
        if name in request.headers:
            again.headers[name] = request.headers[name]
    return await client.send(again)


async def confirm_with_passkey(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    confirmation_id: str,
    params_digest: str,
    authenticator: SoftwareAuthenticator,
) -> httpx.Response:
    """Confirm as the web app's confirmation page does: ask the challenge of
    the page, sign it with the passkey, send the assertion."""
    r = await client.post(
        "/confirmations/challenge", headers=headers, json={"confirmation_id": confirmation_id}
    )
    if r.status_code != 200:
        return r
    issued = r.json()
    return await client.post(
        "/confirmations/confirm",
        headers=headers,
        json={
            "confirmation_id": confirmation_id,
            "params_digest": params_digest,
            "challenge_id": issued["challenge_id"],
            "assertion": authenticator.get(issued["options"]),
        },
    )


#: The software passkey of each person a ``StepUpTransport`` signed for,
#: by user id: one device per person for the whole run, as a person keeps
#: one authenticator.
_DEVICES: dict[uuid.UUID, SoftwareAuthenticator] = {}


async def person_device(user_id: uuid.UUID) -> SoftwareAuthenticator:
    """The person's software passkey, registered on first use.

    Registered by writing the row the registration would write, with the
    authenticator's own credential data: registration has its own tests
    (``api/tests/test_confirmation_passkey.py``), and a test whose subject
    is something else should not need the person's password to reach it."""
    device = _DEVICES.get(user_id)
    if device is not None:
        return device
    from fido2.cose import ES256
    from fido2.webauthn import Aaguid, AttestedCredentialData

    from mycelium_core.db import admin_session
    from mycelium_core.models.passkey import Passkey

    device = SoftwareAuthenticator()
    public = ES256.from_cryptography_key(device.key.public_key())
    data = AttestedCredentialData.create(Aaguid(bytes(16)), device.credential_id, public)
    async with admin_session() as s:
        s.add(
            Passkey(
                user_id=user_id,
                credential_id=device.credential_id,
                credential_data=bytes(data),
                sign_count=0,
                name="test device",
            )
        )
    _DEVICES[user_id] = device
    return device


class StepUpTransport(httpx.AsyncBaseTransport):
    """The client side of the step-up (docs/adr/0112), for tests whose
    subject is not the step-up: an ``ASGITransport`` that, when the server
    holds a person's act for their passkey, signs it with the person's
    software passkey, approves it and sends the same request again, once,
    as ``web/src/api/client.ts`` does. The server's checks all run: the
    signature, the binding to the act, the single use.

    A person with no passkey gets one on the first held act
    (:func:`person_device`). Any other refusal comes back as it came."""

    def __init__(
        self,
        app: Any = None,
        *,
        inner: httpx.AsyncBaseTransport | None = None,
        prefix: str = "",
        **kwargs: Any,
    ) -> None:
        # ``prefix``: where the API is mounted on that server ("/api" behind
        # the web app's proxy).
        self._prefix = prefix
        # ``inner`` is any other transport, a live server's over the network
        # for one: the step-up is the same conversation.
        self._inner = inner or httpx.ASGITransport(app=app, **kwargs)

    async def _send(self, request: httpx.Request) -> httpx.Response:
        response = await self._inner.handle_async_request(request)
        await response.aread()
        return response

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        import json as _json

        from mycelium_core.security import decode_token

        if request.headers.get("transfer-encoding"):
            # A streamed body is sent as it streams, as a client does: it
            # cannot be sent twice, so a held act on it comes back held.
            return await self._send(request)
        content = await request.aread()
        response = await self._send(request)
        for _ in range(2):
            if response.status_code != 403:
                return response
            try:
                code = _json.loads(response.content).get("code")
            except ValueError:
                return response
            if code not in ("step_up.required", "step_up.passkey_none"):
                return response
            bearer = request.headers.get("authorization", "")
            try:
                user_id = uuid.UUID(str(decode_token(bearer.split(" ", 1)[1])["sub"]))
            except Exception:
                return response
            device = await person_device(user_id)
            if code == "step_up.passkey_none":
                response = await self._send(_again(request, content))
                continue
            params = _json.loads(response.content)["params"]
            approve = httpx.Request(
                "POST",
                request.url.copy_with(
                    path=f"{self._prefix}/step-up/{params['step_up_id']}/approve", query=None
                ),
                headers={"authorization": bearer, "content-type": "application/json"},
                content=_json.dumps({"assertion": device.get(params["options"])}).encode(),
            )
            approved = await self._send(approve)
            if approved.status_code != 204:
                return approved
            return await self._send(
                _again(request, content, {"x-mycelium-step-up": params["step_up_id"]})
            )
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


def _again(
    request: httpx.Request, content: bytes, extra: dict[str, str] | None = None
) -> httpx.Request:
    headers = dict(request.headers)
    headers.update(extra or {})
    return httpx.Request(request.method, request.url, headers=headers, content=content)


@contextlib.contextmanager
def approved_act() -> Iterator[None]:
    """Run the enclosed calls as a request the person's passkey approved
    (docs/adr/0112), for a test that calls a reserved service directly in a
    person's session and whose subject is the act, not its approval. The
    approval itself is tested over REST (``api/tests/test_step_up.py``)."""
    from mycelium_core.services import step_up

    token = step_up.approve_this_request(bytes(32))
    try:
        yield
    finally:
        step_up.forget(token)
