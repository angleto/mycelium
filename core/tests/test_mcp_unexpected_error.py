"""What an MCP client is told of an error nobody handled (task bc8fb35b).

The library answers a call that raised with the text of the exception, so a
refused write reached the client as the statement, its parameters and
PostgreSQL's DETAIL, and nothing was logged. Every door is asked here through the
handler a client reaches: the gateway and the registry over HTTP, the stdio
process that bridges to the second, and both servers in memory for the errors no
argument can cause.

Seen on 9d4885d6: 35 of the 48 fail. Thirty find the value in the client's hands;
two find a parser's sentence, about a refusal of the database, where the answer
is to be internal; two, the refusal of a start that nobody sent; one, a log under
another identifier than the response's. The 13 that pass pin what was right.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from asyncpg.exceptions import UniqueViolationError
from httpx import ASGITransport
from mcp import ClientSession, types
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.exceptions import McpError
from mcp.shared.memory import create_connected_server_and_client_session
from sqlalchemy.exc import IntegrityError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from tests_helpers import live_api, stdio_agent, stdio_params

from mycelium_api.app import create_app
from mycelium_core.db import admin_session
from mycelium_core.process_logging import ValueFreeFormatter
from mycelium_core.services.auth import signup
from mycelium_mcp.gateway import gateway
from mycelium_mcp.server import mcp as registry
from mycelium_mcp.server_http import REGISTRY_PATH, RegistryView

_VALUE = "riconoscibile"
#: What each part of an error would show itself by: the value is in all of them.
_WORDS = (
    _VALUE,
    "asyncpg",
    "sqlalche",
    "Violation",
    "IntegrityError",
    "INSERT",
    "DETAIL",
    "parameters",
    "/srv",
)


async def _agent(scope: list[str] | None = None) -> str:
    async with admin_session() as s:
        p = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="Unexpected",
        )
    return await stdio_agent(p.token, p.org_id, scope=scope)


def _logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The lines about an unhandled error, as a server process writes them."""
    formatter = ValueFreeFormatter(logging.Formatter())
    return [formatter.format(r) for r in caplog.records if "unhandled error" in r.getMessage()]


def _internal(result: types.CallToolResult, caplog: pytest.LogCaptureFixture) -> str:
    """Assert ``result`` is the internal answer and nothing more, logged once
    under its identifier; return the line of the log."""
    whole = result.model_dump_json()
    assert [w for w in _WORDS if w in whole] == [], whole
    assert result.isError and result.structuredContent is None and len(result.content) == 1
    error = json.loads(result.content[0].text)["error"]  # type: ignore[union-attr]
    correlation_id = error.pop("correlation_id")
    assert error == {"code": "internal", "detail": "internal error"}
    lines = _logged(caplog)
    assert len(lines) == 1, lines
    assert f"correlation_id={correlation_id} " in lines[0]
    # No other logger says it again. Metering a result that cannot be drawn fails
    # by itself first, and says so as a warning.
    assert len([r for r in caplog.records if r.exc_info and r.levelno >= logging.ERROR]) == 1
    return lines[0]


# --- a real tool, driven to a refusal of the database by its arguments alone ---


#: More hours than the column has digits for. It was a zero character in the
#: title until task e4d25d5d, which refuses that before the tool runs.
_REFUSED = {"title": _VALUE, "estimate_effort_h": 1e12}


async def _over_http(raw: str, origin: str) -> types.CallToolResult:
    async with (
        httpx.AsyncClient(headers={"Authorization": f"Bearer {raw}"}, timeout=300) as h,
        streamable_http_client(f"{origin}/mcp", http_client=h) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        return await session.call_tool(
            "execute_tool", {"name": "create_task", "arguments": _REFUSED}
        )


async def _over_stdio(raw: str, origin: str) -> types.CallToolResult:
    async with (
        stdio_client(stdio_params(raw, origin)) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        return await session.call_tool("create_task", _REFUSED)


@pytest.mark.parametrize("door", [_over_http, _over_stdio])
async def test_a_client_is_not_told_what_the_database_refused(
    door: Callable[[str, str], Any], caplog: pytest.LogCaptureFixture
) -> None:
    raw = await _agent()
    async with live_api() as origin:
        result = await door(raw, origin)
    line = _internal(result, caplog)
    # The log has what whoever runs the service needs, and no value either.
    assert _VALUE not in line
    assert "SQLSTATE 22003" in line and "INSERT INTO" in line


async def test_the_identifier_is_the_one_of_the_request(caplog: pytest.LogCaptureFixture) -> None:
    raw, mine = await _agent(), "chosen-by-the-caller"
    async with live_api() as origin, httpx.AsyncClient(timeout=300) as h:
        response = await h.post(
            f"{origin}/mcp{REGISTRY_PATH}",
            headers={
                "Authorization": f"Bearer {raw}",
                "Accept": "application/json, text/event-stream",
                "X-Correlation-Id": mine,
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "create_task", "arguments": _REFUSED},
            },
        )
    result = types.CallToolResult.model_validate(response.json()["result"])
    assert f"correlation_id={mine} " in _internal(result, caplog)
    assert response.headers["X-Correlation-Id"] == mine


# --- any error, at both servers ------------------------------------------------


@asynccontextmanager
async def _client(door: str) -> AsyncIterator[ClientSession]:
    server = gateway._mcp_server if door == "gateway" else RegistryView(registry)
    async with create_connected_server_and_client_session(server) as session:
        yield session


async def _call(door: str, tool: str, arguments: dict[str, Any]) -> types.CallToolResult:
    async with _client(door) as session:
        if door == "gateway":
            return await session.call_tool("execute_tool", {"name": tool, "arguments": arguments})
        return await session.call_tool(tool, arguments)


def _refused() -> IntegrityError:
    driver = UniqueViolationError(f'duplicate key violates unique constraint "{_VALUE}"')
    driver.detail = f"Key (email)=({_VALUE}) already exists."
    return IntegrityError("INSERT INTO riconoscibile (email) VALUES ($1)", (_VALUE,), driver)


class _Undrawable(Exception):
    def __str__(self) -> str:
        raise RuntimeError(_VALUE)


def _over_a_refusal() -> None:
    """A parser's own sentence, about a string of this call, raised while a
    refusal of the database is handled."""
    try:
        raise _refused()
    except IntegrityError:
        uuid.UUID("zz-bad")


def _wrapping_a_refusal() -> None:
    try:
        raise _refused()
    except IntegrityError as exc:
        raise ValueError(f"cannot save: {exc}") from exc


def _raise(error: Exception) -> Callable[[], None]:
    def run() -> None:
        raise error

    return run


_UNEXPECTED: dict[str, Callable[[], object]] = {
    "the database": _raise(_refused()),
    "no connection left in the pool": _raise(PoolTimeout(f"limit of size 5, {_VALUE}")),
    "a path": _raise(FileNotFoundError(2, "No such file", f"/srv/{_VALUE}/key.pem")),
    "a class and its message": _raise(type(f"{_VALUE}Error", (Exception,), {})(_VALUE)),
    "a plain ValueError": _raise(ValueError(f"{_VALUE} is not a state")),
    "a parser's sentence about another string": _raise(
        ValueError(f"Invalid isoformat string: '{_VALUE}'")
    ),
    "a parser's sentence over a refusal": _over_a_refusal,
    "a wrapped refusal": _wrapping_a_refusal,
    "a group": _raise(ExceptionGroup(_VALUE, [_refused(), ValueError(_VALUE)])),
    "no text to draw": _raise(_Undrawable()),
    "a server the tool is a client of": _raise(
        McpError(types.ErrorData(code=-1, message=f"{_VALUE} from elsewhere"))
    ),
    "a result that cannot be drawn": lambda: {"it": type(_VALUE, (_Undrawable,), {})()},
}


@pytest.mark.parametrize("door", ["gateway", "registry"])
@pytest.mark.parametrize("case", sorted(_UNEXPECTED))
async def test_no_word_of_an_unexpected_error_reaches_a_client(
    door: str, case: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(**_: Any) -> object:
        return _UNEXPECTED[case]()

    tool = registry._tool_manager.get_tool("get_task")
    assert tool is not None
    monkeypatch.setattr(tool, "fn", broken)
    await _agent()
    _internal(await _call(door, "get_task", {"task_id": "zz-bad"}), caplog)


@pytest.mark.parametrize(
    ("door", "place"),
    [
        ("gateway", "mycelium_mcp.gateway.scope_refusal"),
        ("registry", "mycelium_mcp.server_http.scope_refusal"),
        ("gateway", "mycelium_mcp.gateway._record"),
    ],
)
async def test_an_error_before_or_after_the_tool_is_one_too(
    door: str, place: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await _agent()
    monkeypatch.setattr(place, lambda *_: _raise(_refused())())
    _internal(await _call(door, "count_tasks", {}), caplog)


@pytest.mark.parametrize(
    ("door", "place"),
    [
        ("gateway", "mycelium_mcp.gateway.gateway._tool_manager.list_tools"),
        ("registry", "mycelium_mcp.server_http._scope_permits"),
    ],
)
async def test_a_list_of_tools_that_fails_says_nothing_either(
    door: str, place: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await _agent()
    async with _client(door) as session:
        monkeypatch.setattr(place, lambda *_: _raise(_refused())())
        with pytest.raises(McpError) as caught:
            await session.list_tools()
    whole = caught.value.error.model_dump_json()
    assert [w for w in _WORDS if w in whole] == [], whole
    assert caught.value.error.code == types.INTERNAL_ERROR
    [line] = _logged(caplog)
    assert f"correlation_id={caught.value.error.data['error']['correlation_id']} " in line


@pytest.mark.parametrize("path", ["/mcp", f"/mcp{REGISTRY_PATH}"])
async def test_a_credential_check_that_fails_says_nothing_either(
    path: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Before any server is reached, so not through the rule: the web
    framework answers, and the API's own handler writes the log."""

    async def broken(*_: Any, **__: Any) -> None:
        raise _refused()

    monkeypatch.setattr("mycelium_mcp.server_http.agent_tokens_svc.authenticate", broken)
    transport = ASGITransport(app=create_app(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as h:
        response = await h.post(path, headers={"Authorization": "Bearer mycelium_at_x"}, json={})
    assert (response.status_code, response.text) == (500, "Internal Server Error")
    [line] = _logged(caplog)
    assert f"correlation_id={response.headers['X-Correlation-Id']} " in line


async def test_neither_server_has_a_resource_or_a_prompt() -> None:
    """The library answers one that fails with the text of its error, past the
    rule: the first to be added has to bring it there."""
    for served in (gateway, registry):
        assert [
            *await served.list_resources(),
            *await served.list_resource_templates(),
            *await served.list_prompts(),
        ] == []


# --- what is said on purpose ---------------------------------------------------

_UNKNOWN_TASK = "11111111-2222-4333-8444-555555555555"


async def _ours(**_: Any) -> None:
    try:
        raise _refused()
    except IntegrityError as exc:
        raise ToolError("the file is too large: send it in two parts") from exc


@pytest.mark.parametrize(
    ("tool", "arguments", "said"),
    [
        ("get_task", {"task_id": _UNKNOWN_TASK}, "Error executing tool get_task: Task not found"),
        (
            "get_task",
            {"task_id": "zz-bad"},
            "Error executing tool get_task: badly formed hexadecimal UUID string",
        ),
        (
            "list_tasks",
            {"due_on": " 2026-02-30 "},
            "Error executing tool list_tasks: day is out of range for month",
        ),
        (
            "list_tasks",
            {"due_on": "domani"},
            "Error executing tool list_tasks: Invalid isoformat string: 'domani'",
        ),
        ("no_such_tool", {}, "Unknown tool: no_such_tool"),
    ],
)
async def test_what_the_registry_says_to_the_caller_is_untouched(
    tool: str, arguments: dict[str, Any], said: str, caplog: pytest.LogCaptureFixture
) -> None:
    await _agent()
    result = await _call("registry", tool, arguments)
    assert result.isError and result.content[0].text == said  # type: ignore[union-attr]
    assert _logged(caplog) == []


async def test_what_the_gateway_says_to_the_caller_is_untouched(
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _agent()
    absent = await _call("gateway", "get_task", {"task_id": _UNKNOWN_TASK})
    assert not absent.isError
    assert json.loads(absent.content[0].text) == {  # type: ignore[union-attr]
        "error": {"code": "task.not_found", "detail": "Task not found", "params": {}}
    }
    mistyped = await _call("gateway", "get_task", {"task_id": "zz-bad"})
    assert mistyped.isError and mistyped.content[0].text == (  # type: ignore[union-attr]
        "Error executing tool execute_tool: badly formed hexadecimal UUID string"
    )
    unknown = await _call("gateway", "no_such_tool", {})
    assert json.loads(unknown.content[0].text) == {  # type: ignore[union-attr]
        "error": "unknown tool: no_such_tool; call search_tools first"
    }
    assert _logged(caplog) == []


@pytest.mark.parametrize("door", ["gateway", "registry"])
async def test_a_refusal_of_ours_is_untouched(
    door: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await _agent(scope=["tasks:read"])
    shape = await _call(door, "count_tasks", {"wrong": 1})
    assert json.loads(shape.content[0].text)["error"]["code"] == "invalid_arguments"  # type: ignore[union-attr]
    scope = await _call(door, "create_task", {"title": "x"})
    assert "tasks:write" in scope.content[0].text  # type: ignore[union-attr]
    # A tool error of our own, raised as the linter wants it: from another.
    tool = registry._tool_manager.get_tool("get_task")
    assert tool is not None
    monkeypatch.setattr(tool, "fn", _ours)
    ours = await _call(door, "get_task", {"task_id": _UNKNOWN_TASK})
    ran = "execute_tool" if door == "gateway" else "get_task"
    assert ours.isError and ours.content[0].text == (  # type: ignore[union-attr]
        f"Error executing tool {ran}: the file is too large: send it in two parts"
    )
    assert _logged(caplog) == []


@pytest.mark.parametrize("door", ["gateway", "registry"])
async def test_a_time_entry_without_its_start_is_told_what_is_missing(door: str) -> None:
    """The one tool of 386 that, called with what its schema requires, parsed a
    string nobody had sent: the start was optional there, and empty."""
    await _agent()
    result = await _call(door, "add_time_entry", {"duration_seconds": 60})
    error = json.loads(result.content[0].text)["error"]  # type: ignore[union-attr]
    assert (error["code"], error["missing"]) == ("invalid_arguments", ["started_at"])


async def test_the_librarys_own_errors_are_untouched(caplog: pytest.LogCaptureFixture) -> None:
    await _agent()
    async with _client("gateway") as session:
        with pytest.raises(McpError, match=r"^Unknown prompt: none$"):
            await session.get_prompt("none")
        with pytest.raises(McpError, match=r"^Unknown resource: a://b$"):
            await session.read_resource("a://b")  # type: ignore[arg-type]
    async with _client("registry") as session:
        with pytest.raises(McpError, match=r"^Method not found$"):
            await session.list_prompts()
    assert _logged(caplog) == []


@pytest.mark.parametrize("door", ["gateway", "registry"])
async def test_a_cancelled_call_stays_cancelled(
    door: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    started = asyncio.Event()

    async def slow(**_: Any) -> None:
        started.set()
        await asyncio.Event().wait()

    tool = registry._tool_manager.get_tool("get_task")
    assert tool is not None
    monkeypatch.setattr(tool, "fn", slow)
    await _agent()
    wanted = {"task_id": _UNKNOWN_TASK}
    call = asyncio.ensure_future(
        gateway.call_tool("execute_tool", {"name": "get_task", "arguments": wanted})
        if door == "gateway"
        else RegistryView(registry)._call("get_task", wanted)
    )
    begun = asyncio.ensure_future(started.wait())
    await asyncio.wait({call, begun}, return_when=asyncio.FIRST_COMPLETED)
    assert begun.done(), call.exception()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert _logged(caplog) == []
