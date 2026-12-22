"""Adversarial checks of task 675955a7 over the HTTP gateway, the surface a
hosted client (claude.ai) reaches: the official MCP SDK client, a real
uvicorn server, a bearer of an assistant credential.

What is attacked: (a) the original repro and its null variant; (d) whether a
bearer caller can reach the credential tolerance of the in-process path and
name another organisation with ``org_id`` or a ``token`` inside ``arguments``.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from test_mcp_sdk_e2e import _HELPER_TIMEOUT, _Person, _server  # type: ignore[import-not-found]


async def _assistant(base: str, person: _Person) -> str:
    async with httpx.AsyncClient(timeout=_HELPER_TIMEOUT) as h:
        created = await h.post(
            f"{base}/api/ai-assistants",
            headers=person.headers,
            json={"label": "verify", "scope": ["tasks:read", "tasks:write"]},
        )
    assert created.status_code == 200, created.text
    return str(created.json()["raw_secret"])


def _body(result: Any) -> dict[str, Any]:
    return dict(json.loads(result.content[0].text))


async def test_a_bearer_caller_cannot_use_the_credential_tolerance() -> None:
    async with _server() as (base, _edge):
        mine, other = _Person(base), _Person(base)
        await mine.sign_up()
        await other.sign_up()
        secret = await _assistant(base, mine)
        other_secret = await _assistant(base, other)
        # Any org id will do: the point is whether the key is honoured.
        other_org = str(uuid.uuid4())
        client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {secret}"},
            follow_redirects=False,
            timeout=httpx.Timeout(30.0, read=300.0),
        )
        async with (
            client,
            streamable_http_client(f"{base}/mcp", http_client=client) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            outer = await session.call_tool("execute_tool", {"name": "count_tasks", "q": None})
            org_inner = await session.call_tool(
                "execute_tool",
                {"name": "count_tasks", "arguments": {"org_id": other_org}},
            )
            tok_inner = await session.call_tool(
                "execute_tool",
                {"name": "count_tasks", "arguments": {"token": other_secret}},
            )
            org_outer = await session.call_tool(
                "execute_tool", {"name": "count_tasks", "org_id": other_org}
            )
    assert outer.isError and json.loads(outer.content[0].text)["error"]["unknown"] == ["q"]  # type: ignore[union-attr]
    for res in (org_inner, tok_inner):
        err = _body(res)["error"]
        assert err["code"] == "invalid_arguments", err
        assert "from your credential" in err["detail"], err
        # the other credential is never echoed back
        assert other_secret not in json.dumps(err)
    assert org_outer.isError
    assert json.loads(org_outer.content[0].text)["error"]["unknown"] == ["org_id"]  # type: ignore[union-attr]
