"""Third check of task 675955a7 over HTTP: a refused write writes nothing, and
no refusal repeats a credential, whichever key was misspelled."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from test_mcp_sdk_e2e import _Person, _server  # type: ignore[import-not-found]
from test_verify_675955a7_http import _assistant, _body  # type: ignore[import-not-found]


async def _run(calls: list[dict[str, Any]]) -> tuple[str, list[Any]]:
    async with _server() as (base, _edge):
        me = _Person(base)
        await me.sign_up()
        secret = await _assistant(base, me)
        client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {secret}"}, timeout=httpx.Timeout(30.0, read=300.0)
        )
        async with (
            client,
            streamable_http_client(f"{base}/mcp", http_client=client) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            opened = _body(await session.call_tool("execute_tool", {"name": "worker_open"}))
            text = json.dumps(calls).replace("$SECRET", secret)
            filled = json.loads(text.replace("$WORKER", opened["worker_id"]))
            return secret, [await session.call_tool("execute_tool", c) for c in filled]


async def test_a_refused_write_writes_nothing_and_right_forms_run() -> None:
    wrong: list[dict[str, Any]] = [
        {"name": "create_task", "title": "t"},
        {"name": "create_task", "Arguments": {"title": "t", "worker_id": "$WORKER"}},
        {"name": "create_task", "args": '{"title": "t"}'},
        {"name": "create_task", "arguments": {"title": "t", "worker_id": "$WORKER"}, "limit": None},
        {"name": "create_task", "arguments": {"title": "t", "worker_id": "$WORKER", "Title": "u"}},
        {
            "name": "create_task",
            "arguments": {"title": "t", "worker_id": "$WORKER"},
            "x": "L" * 200_000,
        },
    ]
    count = {"name": "count_tasks", "arguments": {}}
    right: dict[str, Any] = {
        "name": "create_task",
        "arguments": '{"title": "t", "worker_id": "$WORKER"}',
    }
    _, out = await _run([*wrong, count, right, count, {**count, "arguments": '{"q": "zz-none"}'}])
    for res in out[: len(wrong)]:
        assert _body(res)["error"]["code"] == "invalid_arguments"
    assert [_body(out[i])["total"] for i in (-4, -2, -1)] == [0, 1, 0]


@pytest.mark.xfail(strict=True, reason="open defect of task 675955a7, check at b6cef731")
async def test_no_refusal_repeats_the_credential() -> None:
    secret, out = await _run(
        [
            {"name": "count_tasks", "Arguments": {"q": "x", "token": "$SECRET"}},
            {"Name": "count_tasks", "arguments": {"q": "x", "token": "$SECRET"}},
        ]
    )
    leaked = [secret in res.content[0].text for res in out]
    assert leaked == [False, False]
