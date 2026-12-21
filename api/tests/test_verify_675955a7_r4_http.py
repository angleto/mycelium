"""Fourth check of task 675955a7 over HTTP: at both addresses a call with a key
the tool does not take writes nothing and repeats no credential, and each
example given, sent back as it is, runs and does what the call asked."""

from __future__ import annotations

import ast
import json
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from test_mcp_sdk_e2e import _Person, _server  # type: ignore[import-not-found]
from test_verify_675955a7_http import _assistant, _body  # type: ignore[import-not-found]

from mycelium_mcp.server_http import REGISTRY_PATH

_NONE = "zz-none"


def _arguments(example: str) -> dict[str, Any]:
    call = ast.parse(example, mode="eval").body
    assert isinstance(call, ast.Call)
    return {str(k.arg): ast.literal_eval(k.value) for k in call.keywords}


async def test_examples_sent_back_run_and_refused_calls_write_nothing() -> None:
    async with _server() as (base, _edge):
        me = _Person(base)
        await me.sign_up()
        secret = await _assistant(base, me)

        def client() -> httpx.AsyncClient:
            return httpx.AsyncClient(
                headers={"Authorization": f"Bearer {secret}"},
                timeout=httpx.Timeout(30.0, read=300.0),
            )

        async with (
            client() as http,
            streamable_http_client(f"{base}/mcp", http_client=http) as (r, w, _),
            ClientSession(r, w) as session,
        ):
            await session.initialize()
            opened = _body(await session.call_tool("execute_tool", {"name": "worker_open"}))
            worker = opened["worker_id"]

            async def total() -> int:
                res = await session.call_tool("execute_tool", {"name": "count_tasks"})
                return int(_body(res)["total"])

            made = {"name": "create_task", "arguments": {"title": "t", "worker_id": worker}}
            await session.call_tool("execute_tool", made)
            assert await total() == 1
            filters: list[dict[str, Any]] = [
                {"name": "count_tasks", "q": _NONE},
                {"name": "count_tasks", "args": {"q": _NONE, "token": secret}},
                {"name": "count_tasks", "Arguments": json.dumps({"q": _NONE, "token": secret})},
                {"Name": "count_tasks", "arguments": {"Q": _NONE}},
                {"name": "count_tasks", "arguments": None, "q": _NONE, "org_id": secret},
            ]
            for call in filters:
                res = await session.call_tool("execute_tool", call)
                assert secret not in res.content[0].text  # type: ignore[union-attr]
                example = _arguments(_body(res)["error"]["example"])
                again = await session.call_tool("execute_tool", example)
                assert _body(again) == {"total": 0}, (call, example)
            writes: list[dict[str, Any]] = [
                {"name": "create_task", "title": "u", "worker_id": worker},
                {"name": "create_task", "args": {"title": "u", "worker_id": worker}},
                {"name": "create_task", "arguments": {"Title": "u", "worker_id": worker}},
            ]
            for n, call in enumerate(writes, start=1):
                res = await session.call_tool("execute_tool", call)
                assert await total() == n
                await session.call_tool("execute_tool", _arguments(_body(res)["error"]["example"]))
                assert await total() == n + 1

        async with (
            client() as http,
            streamable_http_client(f"{base}/mcp{REGISTRY_PATH}", http_client=http) as (r, w, _),
            ClientSession(r, w) as session,
        ):
            await session.initialize()
            res = await session.call_tool("count_tasks", {"Q": _NONE, "token": secret})
            text = res.content[0].text  # type: ignore[union-attr]
            assert res.isError
            assert secret not in text
            right = await session.call_tool("count_tasks", {"q": _NONE})
            assert json.loads(right.content[0].text)["total"] == 0  # type: ignore[union-attr]
            res = await session.call_tool("count_tasks", {"query": _NONE})
            assert res.isError
            assert json.loads(res.content[0].text)["error"]["unknown"] == ["query"]  # type: ignore[union-attr]
