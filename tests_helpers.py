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
import base64
import contextlib
import json as _json
import secrets
import socket
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.mcp_scopes import SCOPE_CATALOG
from mycelium_core.models.ai_assistant import AiAssistant, AssistantRuntime
from mycelium_core.models.identity import Identity
from mycelium_core.models.note import Note
from mycelium_core.services import agent_tokens as agent_tokens_svc
from mycelium_mcp.server import _PRINCIPAL, _PRINCIPAL_SCOPE, acting_as

#: What ``tasks.set_state`` adds to every refusal of a move it names: the
#: move refused and where the task may go instead (task 774fed68).
MOVE_PARAMS = frozenset(
    {"from_state", "from_state_id", "to_state", "to_state_id", "allowed", "allowed_ids"}
)


def refusal_params(params: dict[str, Any]) -> dict[str, Any]:
    """A refusal's own parameters, once it is asserted that it names the
    move it refuses: a pin on the reason stays exact, and a refusal that
    stopped naming the move fails here."""
    if not params.keys() >= MOVE_PARAMS:
        raise AssertionError(f"the refusal does not name its move: {params}")
    return {k: v for k, v in params.items() if k not in MOVE_PARAMS}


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


def web_push_keys() -> tuple[str, str]:
    """The ``p256dh`` and ``auth`` of a browser push subscription (RFC 8291),
    made now: a fresh P-256 public point, uncompressed, and 16 random bytes,
    both base64url without padding as a browser hands them out.

    Generated rather than written down so that no test carries a key-shaped
    literal: the secret scan reads every committed value, and a fixed one
    would have to be allowed by value, file after file."""
    point = (
        ec.generate_private_key(ec.SECP256R1())
        .public_key()
        .public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    )
    return _b64url(point), _b64url(secrets.token_bytes(16))


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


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


async def contract_passed(
    session: AsyncSession, task_id: uuid.UUID, state_id: uuid.UUID, report: Any
) -> Any:
    """``report`` with the check of every assertion of the task's contract
    passed, for a move out of a checking station into a state that closes
    work whose report names none: a test written before the contract (docs/adr/0124) closes as a
    checker that found each assertion passing, a judgment by its word and a
    command by exit 0. Any other move, a report that names assertions, and
    a task with no contract are left as they are."""
    from mycelium_core.models.task import Task
    from mycelium_core.models.workflow import WorkflowState
    from mycelium_core.services import contracts
    from mycelium_core.services.verifications import (
        AssertionOutcome,
        AssertionResult,
        CheckReport,
    )

    closes = (
        await session.execute(select(WorkflowState.closes_work).where(WorkflowState.id == state_id))
    ).scalar_one_or_none()
    from_station = (
        await session.execute(
            select(WorkflowState.checks_work)
            .join(Task, Task.state_id == WorkflowState.id)
            .where(Task.id == task_id)
        )
    ).scalar_one_or_none()
    got = report if report is not None else CheckReport()
    if not closes or not from_station or got.assertions:
        return report
    revision = await contracts.in_force(session, task_id=task_id)
    if revision is None:
        return report
    return got.model_copy(
        update={
            "assertions": [
                AssertionResult(number=int(a["number"]), outcome=AssertionOutcome.pass_)
                if a["kind"] == "judgment"
                else AssertionResult(number=int(a["number"]), exit_code=0, checked_count=1)
                for a in revision.assertions
            ]
        }
    )


async def leave_handoff(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    worker_id: uuid.UUID | None = None,
    what: str = "what this test is not about",
) -> None:
    """Write the handoff a model owes before it leaves a task (docs/adr/0125),
    in a test about something else. The session is the model's own, so the
    handoff is attributed to it and to ``worker_id`` as any write of its is."""
    from mycelium_core.services import agent_workers as workers_svc
    from mycelium_core.services import handoff_form
    from mycelium_core.services import work_handoff as handoff_svc

    await workers_svc.call_worker(session, org_id=org_id, actor_id=actor_id, worker_id=worker_id)
    await handoff_svc.write(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        handoff=handoff_form.HandoffIn.model_validate(handoff_body(what)),
    )


async def handoff_if_owed(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    into_state_id: uuid.UUID,
    worker_id: uuid.UUID | None = None,
) -> None:
    """:func:`leave_handoff` when the move about to be made owes one: a model
    taking the task into a checking station. For the helpers of tests that
    move tasks as anybody, into any state."""
    from mycelium_core.models.task import Task
    from mycelium_core.models.workflow import WorkflowState
    from mycelium_core.services import caller as caller_svc

    if not (await caller_svc.current(session)).is_model:
        return
    owed = (
        await session.execute(
            select(Task.id).where(
                Task.id == task_id,
                Task.state_id != into_state_id,
                select(WorkflowState.checks_work)
                .where(WorkflowState.id == into_state_id)
                .scalar_subquery(),
            )
        )
    ).first()
    if owed is not None:
        await leave_handoff(
            session, org_id=org_id, actor_id=actor_id, task_id=task_id, worker_id=worker_id
        )


async def rest_handoff(
    client: httpx.AsyncClient, headers: dict[str, str], task_id: str, worker_id: str
) -> None:
    """:func:`leave_handoff` over REST, as ``worker_id``."""
    r = await client.post(
        "/tasks/handoff",
        headers={**headers, "X-Mycelium-Worker": worker_id},
        json={**handoff_body(), "task_id": task_id},
    )
    if r.status_code != 200:
        raise AssertionError(r.text)


async def mcp_handoff(task_id: str, worker_id: str = "") -> None:
    """:func:`leave_handoff` over MCP, as the agent the caller's context is."""
    from mycelium_mcp.gateway import execute_tool

    args = {"task_id": task_id, **handoff_body(), **({"worker_id": worker_id} if worker_id else {})}
    out = await execute_tool("task_handoff_write", args)
    if "error" in out:
        raise AssertionError(out)


def handoff_body(what: str = "what this test is not about") -> dict[str, Any]:
    """A handoff that says one thing, as REST and MCP take it."""
    return {
        "done": [{"what": what}],
        "remaining": "",
        "decided": "",
        "doubts": "",
        "outside": [],
    }


@contextlib.contextmanager
def peak_connections() -> Iterator[Callable[[], int]]:
    """The most pool connections held at once inside the block. A request that
    holds one while it waits for a second can be starved by as many like it as
    the pool has connections, so one request at a time shows the defect a
    parallel burst only shows when its timing allows.

    It counts the connections granted, so leave one free beyond those the code
    may take: on a full pool a second one is waited for and never counted.
    One taken before the block must not be given back inside it."""
    from mycelium_core.db import get_engine

    pool = get_engine().sync_engine.pool
    held = peak = 0

    def out(*_: object) -> None:
        nonlocal held, peak
        held += 1
        peak = max(peak, held)

    def back(*_: object) -> None:
        nonlocal held
        held -= 1

    event.listen(pool, "checkout", out)
    event.listen(pool, "checkin", back)
    try:
        yield lambda: peak
    finally:
        event.remove(pool, "checkout", out)
        event.remove(pool, "checkin", back)


_ALEMBIC_INI = Path(__file__).resolve().parent / "core" / "alembic.ini"


async def step_schema(step: str, revision: str) -> None:
    """Run ``alembic <step> <revision>`` on the configured database, then
    close the application's pooled connections.

    A pooled connection keeps the statements it prepared, and a statement
    prepared over a type a step dropped and created again still names the old
    type: its next use fails with "cache lookup failed for type". Seen on
    2026-12-21 once a migration above 0083 added a type (CI run
    50742021010, a test stepping down to 0083 and back). A server never steps
    its own schema, so this is the test's state to reset, not the
    application's. The step runs in a thread because env.py drives its own
    event loop."""
    from alembic import command
    from alembic.config import Config

    from mycelium_core import db as _db

    cfg = Config(str(_ALEMBIC_INI))
    await asyncio.to_thread(getattr(command, step), cfg, revision)
    if _db._engine is not None:
        await _db._engine.dispose()


async def written_by_a_model(
    s: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    note: Note,
    model: str,
    source_note_id: uuid.UUID | None = None,
) -> None:
    """Stamp ``note`` as a model's (``origin_model_id``) the way a generator
    does: with the note it was written from recorded beside it, which the
    database requires at commit (migration 0112). A fresh source note is
    created when the test has none of its own."""
    from mycelium_core.models.note import NoteKind
    from mycelium_core.services import note_derivation
    from mycelium_core.services import notes as notes_svc

    if source_note_id is None:
        source = await notes_svc.create_note(
            s,
            org_id=org_id,
            actor_id=actor_id,
            kind=NoteKind.text,
            title="source",
            text="what the model read",
        )
        source_note_id = source.id
    note.origin_model_id = model
    await s.flush()
    await note_derivation.record(
        s, org_id=org_id, derived_note_id=note.id, source_note_ids=[source_note_id]
    )
