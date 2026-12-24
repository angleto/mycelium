"""An argument the tool does not take is refused, by name, at every level.

``execute_tool`` has two levels: its own (``name``, ``arguments``) and the
concrete tool's, inside ``arguments``. Until task 675955a7 only the inner one
refused a key it did not know. A key written one level too high --
``execute_tool(name='count_tasks', q='...')`` instead of
``arguments={'q': '...'}`` -- was dropped by the argument model of
``execute_tool`` itself, the tool ran with no filter, and a count over the
whole organisation came back looking like the answer to the filtered
question. The same drop happened on every tool the stdio transport serves
directly, because both servers are FastMCP and FastMCP's argument models
ignore an extra key.

The rule now holds in one place (``mycelium_mcp.arg_shape``): a key outside the
published schema is refused with an ``invalid_arguments`` envelope that names
it, says where it belonged, and shows the call in the right shape. The
published schemas say so too (``additionalProperties: false``), and the parity
tests below check the two against each other for every tool, so the schema a
client reads and the check the server runs cannot drift apart.

Observed failing before the change (2026-12-08, on 8d8d3452):
``test_a_filter_written_beside_name_is_refused_not_dropped`` counted 1 task
for a string that matches none, and every stdio and parity test found the
extra key accepted.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from mcp import ClientSession
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session
from tests_helpers import live_api, stdio_agent, stdio_params

from mycelium_core.db import admin_session
from mycelium_core.services.auth import signup
from mycelium_mcp.gateway import describe_tools, execute_tool, gateway, search_tools
from mycelium_mcp.server import _PRINCIPAL, AUTH_PARAMS
from mycelium_mcp.server import mcp as registry

_IMPOSSIBLE = "zz-no-task-has-this-title-" + uuid.uuid4().hex
_BOGUS = "zz_not_an_argument"


async def _principal() -> tuple[uuid.UUID, uuid.UUID, None]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="ArgShape",
        )
    # No token id: a made-up one would be written as the creator's token and
    # break its foreign key.
    return r.user_id, r.org_id, None


def _envelope(exc: BaseException) -> dict[str, Any]:
    """The refusal raised on the MCP call path carries the same envelope the
    inner level returns, as JSON, so a client branches on one shape."""
    body = json.loads(str(exc))
    assert body["error"]["code"] == "invalid_arguments", body
    return dict(body["error"])


# --- the outer level: execute_tool's own arguments ---------------------------


async def test_a_filter_written_beside_name_is_refused_not_dropped() -> None:
    """The reproduction from the task, on the real gateway call path: the
    filtered count is 0, and the misplaced filter used to give the org total."""
    tok = _PRINCIPAL.set(await _principal())
    try:
        made = await execute_tool(name="create_task", arguments={"title": "one task"})
        assert "id" in made, made
        right = await gateway.call_tool(
            "execute_tool", {"name": "count_tasks", "arguments": {"q": _IMPOSSIBLE}}
        )
        assert json.loads(right[0].text)["total"] == 0  # type: ignore[index, union-attr]
        with pytest.raises(ToolError) as caught:
            await gateway.call_tool("execute_tool", {"name": "count_tasks", "q": _IMPOSSIBLE})
    finally:
        _PRINCIPAL.reset(tok)
    err = _envelope(caught.value)
    assert err["tool"] == "execute_tool"
    assert err["unknown"] == ["q"]
    assert "inside 'arguments'" in err["detail"]
    # The example is the call the caller meant, with its own value moved in.
    assert err["example"] == f"execute_tool(name='count_tasks', arguments={{'q': '{_IMPOSSIBLE}'}})"


async def test_misplaced_keys_join_the_arguments_already_given() -> None:
    with pytest.raises(ToolError) as caught:
        await gateway.call_tool(
            "execute_tool",
            {"name": "list_tasks", "arguments": {"limit": 5}, "open_only": True},
        )
    assert _envelope(caught.value)["example"] == (
        "execute_tool(name='list_tasks', arguments={'limit': 5, 'open_only': True})"
    )


async def test_a_misplaced_key_no_level_takes_leaves_no_example() -> None:
    """``project`` is not an argument of ``list_tasks`` either: moved into the
    example it would be refused again, and left out the example would be a
    wider call than the one made."""
    with pytest.raises(ToolError) as caught:
        await gateway.call_tool(
            "execute_tool",
            {"name": "list_tasks", "arguments": {"limit": 5}, "open_only": True, "project": "x"},
        )
    err = _envelope(caught.value)
    assert err["unknown"] == ["open_only", "project"]
    assert "example" not in err
    assert "'project' is not an argument of list_tasks" in err["detail"]


async def test_a_null_beside_name_is_still_a_key_in_the_wrong_place() -> None:
    """Null against absent: a key present with a null value was still written
    somewhere, and it is refused like any other; an absent ``arguments`` (or a
    null one) is the tool with no arguments, which is legal."""
    with pytest.raises(ToolError) as caught:
        await gateway.call_tool("execute_tool", {"name": "ping", "project": None})
    assert _envelope(caught.value)["unknown"] == ["project"]
    for call in ({"name": "ping"}, {"name": "ping", "arguments": None}):
        out = await gateway.call_tool("execute_tool", call)
        assert "error" not in out[0].text  # type: ignore[index, union-attr]


@pytest.mark.parametrize(
    ("tool", "args", "unknown"),
    [
        ("ping", {"verbose": True}, "verbose"),
        ("search_tools", {"query": "tasks", "Limit": 3}, "Limit"),
        ("describe_tools", {"names": ["ping"], "full": True}, "full"),
    ],
)
async def test_every_meta_tool_refuses_a_key_it_does_not_take(
    tool: str, args: dict[str, Any], unknown: str
) -> None:
    with pytest.raises(ToolError) as caught:
        await gateway.call_tool(tool, args)
    err = _envelope(caught.value)
    assert err["tool"] == tool and err["unknown"] == [unknown]


async def test_a_case_slip_is_refused_and_the_right_key_suggested() -> None:
    """Keys are case-sensitive and nothing is folded silently: folding would be
    a second, unpublished set of names. The refusal points at the real one."""
    with pytest.raises(ToolError) as caught:
        await gateway.call_tool("search_tools", {"Query": "tasks"})
    err = _envelope(caught.value)
    assert err["unknown"] == ["Query"]
    assert "did you mean 'query'" in err["detail"]
    assert err["example"] == "search_tools(query='tasks')"


# --- the inner level: the concrete tool's arguments ---------------------------


async def test_an_unknown_inner_key_is_named_with_the_tool_and_an_example() -> None:
    res = await execute_tool(name="count_tasks", arguments={"Q": "x", "open_only": True})
    err = res["error"]
    assert err["code"] == "invalid_arguments" and err["tool"] == "count_tasks"
    assert err["unknown"] == ["Q"]
    assert "did you mean 'q'" in err["detail"]
    assert (
        err["example"]
        == "execute_tool(name='count_tasks', arguments={'q': 'x', 'open_only': True})"
    )
    assert "describe_tools(['count_tasks'])" in err["hint"]


async def test_the_old_short_name_of_the_search_query_is_pointed_at_the_new_one() -> None:
    """``search`` took ``q`` until 2026-12-23. A caller that still sends it is
    refused like any unpublished key, and corrected in one step.

    Observed failing on 062028bc, where ``q`` was the published name."""
    res = await execute_tool(name="search", arguments={"q": "x", "limit": 5})
    err = res["error"]
    assert err["unknown"] == ["q"]
    assert "did you mean 'query'" in err["detail"]
    assert err["example"] == "execute_tool(name='search', arguments={'query': 'x', 'limit': 5})"


async def test_the_search_tools_ask_for_the_query_and_nothing_else() -> None:
    """The two tools a reader alternates between publish the same required set.

    Observed failing on 062028bc: ``['q']`` for one, ``['operation_id',
    'query']`` for the other, and 75 of 408 searches of agents refused for it
    (Claude Code transcripts, 13 to 23 December 2026)."""
    shown = await describe_tools(["search", "memory_search"])
    required = {t["name"]: t["inputSchema"]["required"] for t in shown}
    assert required == {"search": ["query"], "memory_search": ["query"]}


async def test_a_tool_with_no_arguments_refuses_any() -> None:
    res = await execute_tool(name="memory_status", arguments={"verbose": True})
    err = res["error"]
    assert err["unknown"] == ["verbose"] and err["accepted"] == []
    assert "example" not in err


async def test_credential_arguments_are_refused_where_they_would_be_ignored() -> None:
    """With a principal bound (every HTTP call) the credential comes from it
    and a ``token`` in ``arguments`` would be dropped, so it is refused and the
    refusal says why. Without one (the in-process person path the evaluation
    harness uses), ``token`` is how the call authenticates, and it passes."""
    tok = _PRINCIPAL.set(await _principal())
    try:
        res = await execute_tool(name="list_tags", arguments={"token": "abc", "org_id": "x"})
    finally:
        _PRINCIPAL.reset(tok)
    err = res["error"]
    assert err["unknown"] == ["token", "org_id"]
    assert "from your credential" in err["detail"]
    assert err["example"] == "execute_tool(name='list_tags', arguments={})"
    # no principal: not refused for its shape (the bad token fails auth later)
    res = await execute_tool(name="list_tags", arguments={"token": "abc", "org_id": "x"})
    assert not (isinstance(res, dict) and res.get("error", {}).get("code") == "invalid_arguments")


# --- parity: the published schema and the check are the same set ---------------


def _registry_tools() -> list[str]:
    return sorted(t.name for t in registry._tool_manager.list_tools())


async def test_every_published_gateway_schema_is_closed_and_matches_the_check() -> None:
    """For every tool: ``describe_tools`` says ``additionalProperties: false``,
    and ``execute_tool`` given every published key plus one bogus one refuses
    exactly the bogus one. That is both directions at once: no published key is
    refused, no unpublished key is accepted. No principal is bound, so the scope
    gate lets every tool through to the check, and nothing runs."""
    names = _registry_tools()
    assert len(names) > 300  # the instrument sees the whole registry
    for minimal in (True, False):
        described = {d["name"]: d for d in await describe_tools(names, minimal=minimal)}
        assert set(described) == set(names)
        for name in names:
            schema = described[name]["inputSchema"]
            assert schema.get("additionalProperties") is False, name
    described = {d["name"]: d["inputSchema"] for d in await describe_tools(names)}
    for name in names:
        published = list(described[name].get("properties", {}))
        res = await execute_tool(name=name, arguments={**dict.fromkeys(published), _BOGUS: None})
        err = res.get("error") if isinstance(res, dict) else None
        assert isinstance(err, dict) and err.get("code") == "invalid_arguments", (name, res)
        assert err["unknown"] == [_BOGUS], (name, err)
        assert err["accepted"] == published, name


async def test_every_stdio_schema_is_closed_and_matches_the_check() -> None:
    """The stdio server serves the registry directly, auth arguments included."""
    listed = {t.name: t.inputSchema for t in await registry.list_tools()}
    assert sorted(listed) == _registry_tools()
    for name, schema in listed.items():
        assert schema.get("additionalProperties") is False, name
        published = list(schema.get("properties", {}))
        with pytest.raises(ToolError) as caught:
            await registry.call_tool(name, {**dict.fromkeys(published), _BOGUS: None})
        err = _envelope(caught.value)
        assert err["unknown"] == [_BOGUS] and err["accepted"] == published, name


async def test_the_meta_tools_publish_closed_schemas() -> None:
    for tool in await gateway.list_tools():
        assert tool.inputSchema.get("additionalProperties") is False, tool.name


def test_auth_params_are_the_ones_the_registry_declares() -> None:
    """The credential pair the gateway strips and refuses is the pair the
    registry tools actually take; a rename on one side would turn the refusal
    into a silent accept."""
    with_auth = [
        t.name
        for t in registry._tool_manager.list_tools()
        if set(AUTH_PARAMS) <= set(t.parameters.get("properties", {}))
    ]
    assert len(with_auth) > 300


# --- the transports: what a real client receives -------------------------------


async def test_the_refusal_reaches_a_client_as_an_error_result() -> None:
    """Over a real client session (the lowlevel handler both transports use),
    the refusal is ``isError`` with the envelope as its text."""
    async with create_connected_server_and_client_session(gateway._mcp_server) as client:
        res = await client.call_tool("execute_tool", {"name": "count_tasks", "q": _IMPOSSIBLE})
    assert res.isError
    err = _envelope(Exception(res.content[0].text))  # type: ignore[union-attr]
    assert err["unknown"] == ["q"]


async def test_the_stdio_entrypoint_refuses_an_extra_key() -> None:
    """The stdio process itself, spawned as a host spawns it: a bridge to a
    running server (docs/adr/0117), whose registry surface refuses the key.
    The credential pair, which that surface hides from its schemas, is not
    listed among what the tool takes."""
    async with admin_session() as s:
        p = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="ArgShapeStdio",
        )
    raw = await stdio_agent(p.token, p.org_id)
    async with (
        live_api() as origin,
        stdio_client(stdio_params(raw, origin)) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        ok = await session.call_tool("count_tasks", {"open_only": True})
        bad = await session.call_tool("count_tasks", {"project": "x"})
    assert not ok.isError, ok
    assert bad.isError
    err = _envelope(Exception(bad.content[0].text))  # type: ignore[union-attr]
    assert err["tool"] == "count_tasks" and err["unknown"] == ["project"]
    assert not set(AUTH_PARAMS) & set(err["accepted"])


@pytest.mark.parametrize("name", ["execute_tool", "describe_tools", "search_tools"])
async def test_discovery_answers_for_the_surface_s_own_tools(name: str) -> None:
    """Measured on 2.6 before: ``describe_tools(['execute_tool'])`` answered
    ``unknown tool; call search_tools first`` and ``search_tools('execute')``
    did not find it, so a caller that wrote ``args`` for ``arguments`` could
    not read the right name through the surface."""
    (described,) = await describe_tools([name])
    published = {t.name: t.inputSchema for t in await gateway.list_tools()}[name]
    assert set(described["inputSchema"]["properties"]) == set(published["properties"])
    assert described["inputSchema"]["additionalProperties"] is False
    found = await search_tools(name.replace("_", " "), limit=5)
    assert name in {f["name"] for f in found}, found
    ran = await execute_tool(name=name, arguments={})
    assert "call it directly" in ran["error"]


async def test_the_example_of_a_misplaced_slip_is_a_call_both_levels_take() -> None:
    """``Q`` beside ``name``: moved as written, the inner level would refuse
    it again."""
    with pytest.raises(ToolError) as caught:
        await gateway.call_tool("execute_tool", {"name": "count_tasks", "Q": "x"})
    err = _envelope(caught.value)
    assert err["unknown"] == ["Q"]
    assert "'arguments'" not in err["detail"] or "did you mean 'q'" in err["detail"]
    assert "{'q': 'x'}" in err["example"], err["example"]


@pytest.mark.parametrize("name", ["no_such_tool", "count_tasks"])
async def test_a_credential_beside_name_is_never_repeated(name: str) -> None:
    secret = "mycelium_at_" + "s3cr3t" * 4
    with pytest.raises(ToolError) as caught:
        await gateway.call_tool("execute_tool", {"name": name, "token": secret})
    err = _envelope(caught.value)
    assert secret not in json.dumps(err)
    assert "omit it" in err["detail"]
