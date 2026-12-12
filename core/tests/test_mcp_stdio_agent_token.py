"""stdio is a bridge to the server, authenticated with an agent token from its
environment and with nothing else (task 6568cd4d; decisions of 2026-12-09
and 2bd90419 of 2026-12-11; docs/adr/0066, docs/adr/0117).

Until 2026-12-09 stdio took a person's session token as the ``token``
argument of every call, and a model confirmed its own proposal and did the
person's act over REST (2.6 at e67cb8cd, 200 on both). From then to
2026-12-11 it took an agent token but served the tools in-process, so it ran
with the database credential, and a model with raw SQL decided its own
proposal (second verification). Now the process reads the server's registry
address (``MYCELIUM_MCP_URL``) and an agent token
(``MYCELIUM_MCP_AGENT_TOKEN``), forwards every message to the server, and
refuses to start with a database credential in its environment. The server
publishes the token as the caller, gates every tool by its scope, and lists
and tells of only what the scope permits (``server_http.RegistryView``).

Attacked here, each on the real ``python -m mycelium_mcp.main`` process
against a real server (``live_api``), and each with the mutant this file
kills (run on 2026-12-11 and reverted; the earlier ones on 2026-12-09):

* the process holds no database credential: ``serve`` not checking the
  environment fails ``test_stdio_refuses_to_start_with_a_database_credential``
  (each case); ``main`` importing ``services.agent_tokens`` again, which
  reaches the database, fails ``test_the_bridge_imports_nothing_that_reaches_
  the_database``. The process the web app's snippet starts is measured in
  ``/proc`` by the verification
  (``test_the_process_the_snippet_starts_holds_no_database_credential``);
* a person's session token does not open stdio, in the environment, as an
  argument, or on a call with no transport: ``authenticate`` accepting any
  token fails ``test_a_persons_token_does_not_start_stdio``; the view not
  refusing a ``token`` argument fails
  ``test_a_token_argument_is_refused_with_what_to_do``; ``_tenant`` decoding
  the argument again fails ``test_a_call_with_no_transport_is_refused``;
* a revoked token stops the process at start, with what to do:
  ``Bridge.check`` returning None fails
  ``test_a_revoked_token_does_not_start_stdio``;
* a token without a scope is refused on stdio exactly as on HTTP: the view
  yielding no refusal fails the stdio case of
  ``test_a_scope_the_token_lacks_is_refused_on_both_transports``;
* an act reserved to a person, called on stdio, is a proposal: ``bind_tool``
  binding it as the act fails ``test_an_act_reserved_to_a_person_is_a_proposal_on_stdio``;
* the same agent token does not do the act over REST.

The web app's snippet is started as rendered, and answers, in the
verification of this task (``test_the_web_snippet_runs_with_the_token_the_web_
page_mints``); the copy this file kept of it is gone.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest
from _fake_embedder import FakeEmbedder  # type: ignore[import-not-found]
from httpx import AsyncClient
from mcp import ClientSession
from mcp.client.stdio import stdio_client
from tests_helpers import (
    StepUpTransport,
    as_agent,
    live_api,
    seed_ai_assistant_identity,
    stdio_params,
)

from mycelium_api.main import app
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import AuthError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import agent_tokens as agent_tokens_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import signup
from mycelium_mcp import gateway
from mycelium_mcp.main import TOKEN_ENV, URL_ENV, authenticate, database_credentials
from mycelium_mcp.server import _PRINCIPAL, whoami
from mycelium_mcp.server_http import REGISTRY_PATH

_REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


class _Person:
    def __init__(self, jwt: str, org: uuid.UUID, user: uuid.UUID) -> None:
        self.jwt, self.org, self.user = jwt, org, user

    async def token(self, scope: list[str] | None = None) -> str:
        """An agent token of this person: bare (every scope key), or bound
        to an assistant granted exactly ``scope``."""
        async with tenant_session(str(self.org), str(self.user), actor_kind="human_api") as s:
            assistant_id = None
            if scope is not None:
                identity = await seed_ai_assistant_identity(
                    s, org_id=self.org, user_id=self.user, scope=scope
                )
                assistant_id = identity.ai_assistant_id
            minted = await agent_tokens_svc.mint(
                s, org_id=self.org, actor_id=self.user, name="stdio", assistant_id=assistant_id
            )
        return minted.raw

    async def task(self) -> str:
        async with tenant_session(str(self.org), str(self.user), actor_kind="human_api") as s:
            task = await tasks_svc.create_task(s, org_id=self.org, actor_id=self.user, title="t")
        return str(task.id)


async def _person() -> _Person:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="STDIO",
        )
    return _Person(r.token, r.org_id, r.user_id)


@asynccontextmanager
async def _stdio(env_token: str) -> AsyncIterator[ClientSession]:
    async with (
        live_api() as origin,
        stdio_client(stdio_params(env_token, origin)) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        yield session


async def _run(env: dict[str, str]) -> tuple[int, str]:
    """The process started with ``env`` and an empty stdin, a client that
    closes at once: its exit status and what it told the person."""
    run = await anyio.run_process(
        [sys.executable, "-m", "mycelium_mcp.main"],
        input=b"",
        env={"PATH": os.environ.get("PATH", ""), **env},
        check=False,
    )
    return run.returncode, run.stderr.decode()


def _answer(result: Any) -> Any:
    """What a tool answered, as the client reads it."""
    text = result.content[0].text
    assert not result.isError, text
    return json.loads(text)


# ----- a person's token does not open stdio ---------------------------------


async def test_a_persons_token_does_not_start_stdio() -> None:
    p = await _person()
    with pytest.raises(AuthError) as refused:
        authenticate(p.jwt)
    assert refused.value.code == MessageCode.AUTH_STDIO_AGENT_TOKEN
    # Refused before it is sent anywhere: the address answers nothing.
    status, stderr = await _run({TOKEN_ENV: p.jwt, URL_ENV: "http://127.0.0.1:9/mcp/registry"})
    assert status == 2, stderr
    # Readable: it names the variable to set and where the token comes from.
    assert TOKEN_ENV in stderr and "agent token" in stderr, stderr


async def test_a_revoked_token_does_not_start_stdio() -> None:
    p = await _person()
    raw = await p.token()
    async with tenant_session(str(p.org), str(p.user), actor_kind="human_api") as s:
        principal = await agent_tokens_svc.authenticate(raw)
        assert principal is not None and principal.token_id is not None
        await agent_tokens_svc.revoke(s, org_id=p.org, actor_id=p.user, token_id=principal.token_id)
    async with live_api() as origin:
        status, stderr = await _run({TOKEN_ENV: raw, URL_ENV: f"{origin}/mcp{REGISTRY_PATH}"})
    assert status == 2, stderr
    assert "revoked" in stderr and "create a new one" in stderr, stderr


async def test_stdio_needs_the_servers_address() -> None:
    p = await _person()
    status, stderr = await _run({TOKEN_ENV: await p.token()})
    assert status == 2, stderr
    assert URL_ENV in stderr, stderr


# ----- the process holds no database credential -----------------------------


@pytest.mark.parametrize(
    "env",
    [
        {"MYCELIUM_DATABASE_URL": "postgresql+asyncpg://mycelium_app:pw@db:5432/m"},
        {"MYCELIUM_DATABASE_URL_SYNC": "postgresql+psycopg://mycelium:pw@db:5432/m"},
        {"MYCELIUM_DB_APP_PASSWORD": "pw"},
        {"PGPASSWORD": "pw"},
        {"DATABASE_URL": "postgres://u:pw@db/m"},
        # A credential under a name of the person's own, caught by its value.
        {"MY_DB": "postgresql://mycelium_app:pw@localhost:5432/mycelium"},
    ],
    ids=["url", "url_sync", "app_password", "pgpassword", "database_url", "by_value"],
)
async def test_stdio_refuses_to_start_with_a_database_credential(env: dict[str, str]) -> None:
    """The process a model's client starts holds no database credential
    (docs/adr/0117): one in its environment is refused at start, naming the
    variable, before the token or the address are read."""
    p = await _person()
    status, stderr = await _run(
        {TOKEN_ENV: await p.token(), URL_ENV: "http://127.0.0.1:9/mcp/registry", **env}
    )
    assert status == 2, stderr
    assert next(iter(env)) in stderr and "database credential" in stderr, stderr


def test_a_database_name_that_is_not_a_credential_is_not_refused() -> None:
    """The pool settings share the prefix and open nothing."""
    assert database_credentials({"MYCELIUM_DB_POOL_SIZE": "10", "HOME": "/home/u"}) == []


async def test_the_bridge_imports_nothing_that_reaches_the_database() -> None:
    """What the process loads, measured in a fresh interpreter: no database
    driver, no ORM, not Mycelium's settings, no session. A credential it
    cannot use is one it has no reason to be given. (``pydantic_settings`` is
    loaded, by the MCP SDK's own server package, and reads no Mycelium
    variable.)"""
    probe = (
        "import sys, mycelium_mcp.main; "
        "print(sorted(m for m in sys.modules if m.split('.')[0] in "
        "{'sqlalchemy', 'asyncpg', 'psycopg'} "
        "or m in {'mycelium_core.db', 'mycelium_core.config'}))"
    )
    run = await anyio.run_process(
        [sys.executable, "-c", probe], env={"PATH": os.environ.get("PATH", "")}, check=False
    )
    assert run.returncode == 0, run.stderr.decode()
    assert run.stdout.decode().strip() == "[]", run.stdout.decode()


async def test_a_token_argument_is_refused_with_what_to_do() -> None:
    p = await _person()
    async with _stdio(await p.token()) as session:
        listed = {t.name: t for t in (await session.list_tools()).tools}
        answer = _answer(await session.call_tool("whoami", {"token": p.jwt}))
    # The client is not shown arguments that do not authenticate.
    assert "token" not in listed["whoami"].inputSchema.get("properties", {})
    assert answer["error"]["code"] == MessageCode.AUTH_STDIO_AGENT_TOKEN.value
    assert TOKEN_ENV in answer["error"]["detail"]


async def test_a_call_with_no_transport_is_refused() -> None:
    """The tool functions read the caller the transport published, never
    their ``token`` argument: called with a person's token and nothing
    published, they refuse."""
    p = await _person()
    assert _PRINCIPAL.get() is None
    with pytest.raises(AuthError) as refused:
        await whoami(token=p.jwt, org_id=str(p.org))
    assert refused.value.code == MessageCode.AUTH_STDIO_AGENT_TOKEN


async def test_stdio_runs_as_the_agent_token() -> None:
    p = await _person()
    async with _stdio(await p.token()) as session:
        me = _answer(await session.call_tool("whoami", {}))
    assert me["identity"]["user_id"] == str(p.user)
    assert me["org_id"] == str(p.org)


# ----- one scope gate for both transports -----------------------------------


@pytest.mark.parametrize("transport", ["http", "stdio"])
async def test_a_scope_the_token_lacks_is_refused_on_both_transports(transport: str) -> None:
    p = await _person()
    raw = await p.token(scope=["tasks:read"])
    args = {"title": "not allowed"}
    if transport == "http":
        # What the HTTP bearer middleware publishes, then the gateway's call.
        async with as_agent(raw):
            answer = await gateway.execute_tool(name="create_task", arguments=args)
    else:
        async with _stdio(raw) as session:
            answer = _answer(await session.call_tool("create_task", args))
    assert answer == {
        "error": {
            "code": MessageCode.MCP_SCOPE_DENIED.value,
            "detail": "this assistant's scope does not permit this tool",
            "tool": "create_task",
            "required_scope": "tasks:write",
        }
    }


async def test_stdio_lists_only_what_the_scope_permits() -> None:
    """Never offer a tool that will be refused: what ``tools/list`` shows a
    scoped token is what the gateway's search shows it."""
    p = await _person()
    async with _stdio(await p.token(scope=["tasks:read"])) as session:
        listed = {t.name for t in (await session.list_tools()).tools}
    assert "list_tasks" in listed and "whoami" in listed
    assert "create_task" not in listed


# ----- a person's act ---------------------------------------------------------


async def test_an_act_reserved_to_a_person_is_a_proposal_on_stdio() -> None:
    p = await _person()
    task_id = await p.task()
    async with _stdio(await p.token()) as session:
        answer = _answer(
            await session.call_tool("set_task_budget", {"task_id": task_id, "tokens": 999})
        )
    assert answer["status"] == "pending", answer
    assert answer["operation"] == "tasks.set_budget"


async def test_the_same_token_does_not_do_the_act_over_rest() -> None:
    p = await _person()
    task_id = await p.task()
    raw = await p.token()
    h = {
        "Authorization": f"Bearer {raw}",
        "X-Workspace-Id": str(p.org),
        "X-Workspace-Role": "owner",
    }
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        r = await c.post("/tasks/budget", headers=h, json={"task_id": task_id, "tokens": 777})
    assert r.status_code == 403, r.text
    assert r.json()["code"] == MessageCode.AGENT_PERSON_ONLY.value
