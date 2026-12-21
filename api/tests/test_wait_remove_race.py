"""Two removals of one wait at once end it once (docs/adr/0129).

The row is taken out in one statement, so one call has it and the other is
told there is none. Read first and deleted after, both had it, and the second
answered 500 on the key of the kept row (found by a check of task fe7fa7e7).
Whoever loses, what was removed can be put back."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import httpx
import pytest
from test_held_back_surfaces import (  # type: ignore[import-not-found]
    TOOLS,
    _client,
    _code,
    _confirm,
    _waits,
    _Ws,
    _ws,
)
from tests_helpers import as_agent

from mycelium_mcp.server import remove_dependency
from mycelium_mcp.tools_notes import TOOLS as NOTE_TOOLS

Remove = Callable[[_Ws, str, str], Awaitable[httpx.Response]]


async def _delete(ws: _Ws, succ: str, dep: str) -> httpx.Response:
    return await ws.c.delete(f"/dependencies/{dep}", headers=ws.h)


async def _disconnect(ws: _Ws, succ: str, dep: str) -> httpx.Response:
    return await ws.c.post(
        "/connections/disconnect",
        headers=ws.h,
        json={
            "this_kind": "task",
            "this_id": succ,
            "handle": f"dep:{dep}",
            "that_kind": "task",
        },
    )


@pytest.mark.parametrize(
    "doors", [(_delete, _delete), (_disconnect, _disconnect), (_delete, _disconnect)]
)
async def test_two_removals_at_once_end_the_wait_once(doors: tuple[Remove, Remove]) -> None:
    async with _client() as c:
        ws = await _ws(c)
        pred, succ = await ws.task("a"), await ws.task("b")
        for _ in range(5):
            dep = await ws.fs(pred, succ)
            got = await asyncio.gather(*(door(ws, succ, dep) for door in doors))
            codes = sorted(r.status_code for r in got)
            assert codes[0] in (200, 204) and codes[1] == 404, [r.text for r in got]
            assert await _waits(ws, succ) == []
            r = await c.post("/dependencies/restore", headers=ws.h, json={"dependency_id": dep})
            assert r.status_code == 200, r.text
            assert (await _delete(ws, succ, dep)).status_code == 204


async def test_a_confirmed_proposal_and_a_removal_at_once_end_the_wait_once() -> None:
    async with _client() as c:
        ws = await _ws(c)
        pred, succ = await ws.task("a"), await ws.task("b")
        for _ in range(5):
            dep = await ws.fs(pred, succ)
            async with as_agent(ws.agent):
                prop = await TOOLS["release_dependency_hold"](
                    token="", org_id="", dependency_id=dep
                )
            answered, removed = await asyncio.gather(
                _confirm(ws, prop["decision_id"]), _delete(ws, succ, dep)
            )
            codes = (answered.status_code, removed.status_code)
            # The one that loses is refused in words, never with a fault.
            assert codes in {(200, 404), (404, 204), (409, 204)}, (answered.text, removed.text)
            assert await _waits(ws, succ) == []


async def test_an_agent_is_refused_before_anything_is_taken_out() -> None:
    async with _client() as c:
        ws = await _ws(c)
        pred, succ = await ws.task("a"), await ws.task("b")
        dep = await ws.fs(pred, succ)
        before = await _waits(ws, succ)
        async with as_agent(ws.agent):
            for refused in (
                await _code(remove_dependency, token="", org_id="", dependency_id=dep),
                await _code(
                    NOTE_TOOLS["disconnect_items"],
                    token="",
                    org_id="",
                    this_kind="task",
                    this_id=succ,
                    handle=f"dep:{dep}",
                    that_kind="task",
                ),
            ):
                assert refused == "task.hold.release"
        assert await _waits(ws, succ) == before
        # Nor is there anything kept to put back.
        r = await c.post("/dependencies/restore", headers=ws.h, json={"dependency_id": dep})
        assert (r.status_code, r.json()["code"]) == (404, "dependency.not_removed")
