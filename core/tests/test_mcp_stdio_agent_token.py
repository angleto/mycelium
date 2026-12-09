"""stdio authenticates with an agent token from its environment, and with
nothing else (task 6568cd4d, decision of 2026-12-09; docs/adr/0066).

Until that day stdio took a person's session token as the ``token`` argument
of every call. The model held it, and the web app took the same token as the
person's: measured on 2.6 at e67cb8cd, the model confirmed its own proposal
(``POST /confirmations/confirm``, 200) and did the person's act directly
(``POST /tasks/budget``, 200). Before that, until task f34a0292, it took an
agent token with no scope gate. Now the process reads
``MYCELIUM_MCP_AGENT_TOKEN`` once when it starts, publishes that token as the
caller of every call (``server.acting_as``), and puts the HTTP gateway's
scope gate (``server.scope_refusal``) before every tool.

This file replaces ``test_mcp_stdio_person_only``, which pinned the contract
the decision reverses: an agent token refused, a person's token accepted.

Attacked here, each on the real ``python -m mycelium_mcp.main`` process
where the transport is what decides, and each with the mutant this file
kills (run on 2026-12-09 and reverted):

* a person's session token does not open stdio, in the environment, as an
  argument, or on a call with no transport: ``authenticate`` accepting any
  token that is not an agent's fails ``test_a_persons_token_does_not_start_stdio``;
  the guard ignoring a ``token`` argument fails
  ``test_a_token_argument_is_refused_with_what_to_do``; ``_tenant`` decoding
  the argument again as before fails ``test_a_call_with_no_transport_is_refused``;
* a token without a scope is refused on stdio exactly as on HTTP: the guard
  yielding no refusal fails the stdio case of
  ``test_a_scope_the_token_lacks_is_refused_on_both_transports``;
* an act reserved to a person, called on stdio, is a proposal: ``bind_tool``
  binding it as the act fails ``test_an_act_reserved_to_a_person_is_a_proposal_on_stdio``;
* the same agent token does not do the act over REST: the REST gate letting
  an agent token reach a route reserved to a person fails
  ``test_the_same_token_does_not_do_the_act_over_rest``.

The connection snippet of the web app (task 7272ab25) is started as shown
and answers ``whoami``: ``test_the_web_snippet_starts_a_server_that_answers``.
"""

from __future__ import annotations

import json
import os
import re
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest
from _fake_embedder import FakeEmbedder  # type: ignore[import-not-found]
from httpx import ASGITransport, AsyncClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from tests_helpers import as_agent, seed_ai_assistant_identity

from mycelium_api.main import app
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import AuthError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import agent_tokens as agent_tokens_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import signup
from mycelium_mcp import gateway
from mycelium_mcp.main import TOKEN_ENV, authenticate
from mycelium_mcp.server import _PRINCIPAL, whoami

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
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mycelium_mcp.main"],
        env={**os.environ, TOKEN_ENV: env_token},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        yield session


def _answer(result: Any) -> Any:
    """What a tool answered, as the client reads it."""
    text = result.content[0].text
    assert not result.isError, text
    return json.loads(text)


# ----- a person's token does not open stdio ---------------------------------


async def test_a_persons_token_does_not_start_stdio() -> None:
    p = await _person()
    with pytest.raises(AuthError) as refused:
        await authenticate(p.jwt)
    assert refused.value.code == MessageCode.AUTH_STDIO_AGENT_TOKEN
    run = await anyio.run_process(
        [sys.executable, "-m", "mycelium_mcp.main"],
        env={**os.environ, TOKEN_ENV: p.jwt},
        check=False,
    )
    stderr = run.stderr.decode()
    assert run.returncode == 2, stderr
    # Readable: it names the variable to set and where the token comes from.
    assert TOKEN_ENV in stderr and "agent token" in stderr, stderr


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
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/tasks/budget", headers=h, json={"task_id": task_id, "tokens": 777})
    assert r.status_code == 403, r.text
    assert r.json()["code"] == MessageCode.AGENT_PERSON_ONLY.value


# ----- the web app's snippet (task 7272ab25) ----------------------------------


def _snippet() -> tuple[str, list[str], list[str]]:
    """The command, arguments and environment keys the web app's snippet
    shows, read from the component that renders it."""
    src = (_REPO / "web/src/components/McpConnect.tsx").read_text()
    command = re.search(r"command: '([^']+)'", src)
    args = re.search(r"args: \[([^\]]+)\]", src)
    env = re.search(r"env: \{([^}]+)\}", src)
    assert command and args and env, "the snippet's shape moved; read it again"
    return (
        command.group(1),
        re.findall(r"'([^']+)'", args.group(1)),
        re.findall(r"(\w+):", env.group(1)),
    )


async def test_the_web_snippet_starts_a_server_that_answers() -> None:
    command, args, env_keys = _snippet()
    assert env_keys == [TOKEN_ENV]
    p = await _person()
    raw = await p.token()
    params = StdioServerParameters(
        command=command,
        args=[a.replace("/path/to/mycelium", str(_REPO)) for a in args],
        # The server's own settings are this test's environment, which is
        # what the checkout's .env holds where the snippet is used.
        env={**os.environ, TOKEN_ENV: raw},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        me = _answer(await session.call_tool("whoami", {}))
    assert me["identity"]["user_id"] == str(p.user)
