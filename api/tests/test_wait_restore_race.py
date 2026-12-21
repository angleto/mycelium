"""Two presses of Undo put a wait back once (docs/adr/0129).

The removed row is taken out in one statement, so of two calls at once one
has it and the other is told there is nothing to put back; neither makes a
second dependency nor fails with an unhandled error."""

from __future__ import annotations

import asyncio

from test_held_back_surfaces import _client, _waits, _ws  # type: ignore[import-not-found]


async def test_two_undos_at_once_put_the_wait_back_once() -> None:
    async with _client() as c:
        ws = await _ws(c)
        pred, succ = await ws.task("a"), await ws.task("b")
        dep = await ws.fs(pred, succ)
        for _ in range(5):
            assert (await c.delete(f"/dependencies/{dep}", headers=ws.h)).status_code in (200, 204)
            got = await asyncio.gather(
                *(
                    c.post("/dependencies/restore", headers=ws.h, json={"dependency_id": dep})
                    for _ in range(4)
                )
            )
            assert sorted(r.status_code for r in got) == [200, 404, 404, 404], [r.text for r in got]
            assert [w["id"] for w in await _waits(ws, succ)] == [dep]
