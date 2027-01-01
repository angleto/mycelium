"""What ``POST /mcp`` and its registry answer to a body nobody can read, and to a
string no column can hold (task e4d25d5d). Seen failing: a zero in an argument on
d87ee7608, "internal error" at both doors; the bodies of ``_UNREADABLE`` on
80610c399, 500 at both, but half a pair in the id or the tool's name, which the
gateway answered 200 with nothing in it."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
from tests_helpers import live_api, stdio_agent

from mycelium_core.db import admin_session
from mycelium_core.services.auth import signup
from mycelium_mcp.server_http import REGISTRY_PATH

_JSON = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

#: Each door by its path below the mount.
_DOORS = {"gateway": "", "registry": REGISTRY_PATH}

_Post = Callable[..., Awaitable[httpx.Response]]


@asynccontextmanager
async def _server() -> AsyncIterator[_Post]:
    """Send bytes to either door of one server: no client writes half of a
    surrogate pair, or a body that is no text."""
    async with admin_session() as s:
        email = f"{uuid.uuid4().hex[:10]}@example.test"
        p = await signup(s, email=email, password="pw-strong-123", org_name="T")
    bearer = {"Authorization": f"Bearer {await stdio_agent(p.token, p.org_id)}"}
    async with live_api() as origin, httpx.AsyncClient(timeout=300) as h:

        async def post(door: str, body: bytes, *, known: bool = True) -> httpx.Response:
            headers = _JSON | (bearer if known else {})
            return await h.post(f"{origin}/mcp{_DOORS[door]}", content=body, headers=headers)

        yield post


def _message(name: bytes, arguments: bytes, id_: bytes = b"1") -> bytes:
    return (
        b'{"jsonrpc": "2.0", "id": %s, "method": "tools/call",'
        b' "params": {"name": "%s", "arguments": %s}}' % (id_, name, arguments)
    )


async def _call(post: _Post, door: str, tool: str, arguments: bytes) -> dict[str, Any]:
    """What ``tool`` answers to the bytes of its arguments."""
    name = tool.encode()
    if door == "gateway":
        name, arguments = b"execute_tool", b'{"name": "%s", "arguments": %s}' % (name, arguments)
    r = await post(door, _message(name, arguments))
    # The gateway answers as a stream of one event, the registry as JSON.
    whole = r.text.partition("data: ")[2] or r.text
    return json.loads(json.loads(whole)["result"]["content"][0]["text"])  # type: ignore[no-any-return]


_UNREADABLE = {
    "not utf-8": b"\xff\xfe\xfd",
    "a latin-1 byte in a string": _message(b"ping\xe9", b"{}"),
    "half a pair in the tool's name": _message(rb"ping\ud800", b"{}"),
    "half a pair in the id": _message(b"ping", b"{}", rb'"a\ud800"'),
    "half a pair in an argument": _message(b"create_task", rb'{"title": "a\ud800"}'),
    "half a pair in the id, after a zero": _message(b"ping", rb'{"a": "\u0000"}', rb'"a\ud800"'),
    "20,000 deep": _message(b"ping", b'{"a": %s}' % (b"[" * 20_000 + b"]" * 20_000)),
    "a number of 5,000 digits": _message(b"ping", b'{"a": %s}' % (b"1" * 5_000)),
    "cut": b"{",
    "empty": b"",
}


async def test_a_body_nobody_can_read_is_refused_at_both_doors() -> None:
    wrong = []
    async with _server() as post:
        for door in _DOORS:
            for name, body in _UNREADABLE.items():
                r = await post(door, body)
                said = r.json() if r.status_code == 400 else {}
                message = said.get("error", {}).get("message", "")
                # Its own words, never the codec's.
                if said.get("error", {}).get("code") != -32700 or "codec" in message:
                    wrong.append((door, name, r.status_code, r.text[:200]))
                # Who is not known is told so, and nothing of the body.
                if (await post(door, body, known=False)).status_code != 401:
                    wrong.append((door, name, "anonymous", 0))
    assert wrong == []


_REFUSED = [
    ("create_task", rb'{"title": "a\u0000"}'),
    ("memory_search", rb'{"query": "a\u0000"}'),
    ("list_tasks", rb'{"q": "a\u0000"}'),
    ("create_task", rb'{"title": "a", "b\u0000": 1}'),
    # A list written as JSON in a string, which is parsed after the message is:
    # the half pair is text until then.
    ("create_task", rb'{"title": "a", "tag_ids": "[\"\\ud800\"]"}'),
]


async def test_a_tool_refuses_it_as_an_argument_and_takes_what_only_looks_like_it() -> None:
    """A zero is refused by the tool and not with the message: the answer names
    the argument, which whoever called can correct."""
    wrong = []
    async with _server() as post:
        for door in _DOORS:
            for tool, arguments in _REFUSED:
                answer = await _call(post, door, tool, arguments)
                error = answer.get("error", {})
                if (error.get("code"), error.get("tool")) != ("invalid_arguments", tool):
                    wrong.append((door, tool, arguments, answer))
            made = await _call(post, door, "create_task", rb'{"title": "a\\u0000 \ud83c\udf44"}')
            if "id" not in made:
                wrong.append((door, "create_task", b"text", made))
            # The parser reads two bytes a character too, full of zero bytes.
            listed = await post(door, _message(b"ping", b"{}").decode().encode("utf-16"))
            if listed.status_code != 200 or "result" not in listed.text:
                wrong.append((door, "ping", b"utf-16", {"said": listed.text}))
    assert wrong == []
