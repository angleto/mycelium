"""Sixth check of problem reports (docs/adr/0130): attacks on the feed as
ffd6314e left it, numbered by a deferred trigger at the commit. All were
observed passing at 9277ba1d."""

from __future__ import annotations

import asyncio
import json
import random
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from test_report_intake import (  # type: ignore[import-not-found]
    Installation,
    _paired,
    _world_and_installation,
)
from test_user_reports import _World  # type: ignore[import-not-found]
from test_user_reports_attacks import _back_from  # type: ignore[import-not-found]
from test_user_reports_attacks_r4 import _answer  # type: ignore[import-not-found]
from test_verification_record import _embedder  # type: ignore[import-not-found]

from mycelium_core.db import admin_session, tenant_checkpoint
from mycelium_core.errors import DomainError
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import trash as trash_svc
from mycelium_core.services import user_reports as svc

__all__ = ["_embedder"]
pytestmark = pytest.mark.usefixtures("_embedder")


async def _unnumbered() -> int:
    async with admin_session() as s:
        n: int = (
            await s.execute(text("SELECT count(*) FROM report_feed WHERE seq IS NULL"))
        ).scalar_one()
    return n


async def _changed(inst: Installation, after: int) -> list[uuid.UUID]:
    return [r.report_id for r in (await inst.changes(after)).reports]


async def _write(s: Any, w: _World, task_id: uuid.UUID, body: str) -> None:
    await svc.answer(
        s, org_id=w.op_org, actor_id=w.op_user, task_id=task_id, body=body, asks_answer=False
    )


async def _set(s: Any, w: _World, task_id: uuid.UUID, state: uuid.UUID) -> None:
    t = await tasks_svc.get_task(s, org_id=w.op_org, task_id=task_id)
    await tasks_svc.set_state(
        s,
        org_id=w.op_org,
        actor_id=w.op_user,
        task_id=task_id,
        expected_version=t.version,
        state_id=state,
    )


async def test_a_change_undone_is_not_told_and_the_others_are() -> None:
    w, inst = await _world_and_installation()
    a, b, c = [(await inst.file(n)).report_id for n in "abc"]
    ta, tb, tc = [(await w.task_of(r)).id for r in (a, b, c)]
    start = (await inst.changes()).cursor
    async with w.operator() as s:
        with pytest.raises(RuntimeError):
            async with s.begin_nested():
                await _write(s, w, ta, "undone")
                raise RuntimeError
        await _write(s, w, tb, "kept")
        with pytest.raises(RuntimeError):
            async with s.begin_nested():
                await _write(s, w, tb, "undone")
                await _write(s, w, tc, "undone")
                raise RuntimeError
    assert await _changed(inst, start) == [b]
    assert await _unnumbered() == 0


async def test_a_checkpoint_numbers_what_it_commits() -> None:
    w, inst = await _world_and_installation()
    a, b = [(await inst.file(n)).report_id for n in "ab"]
    ta, tb = [(await w.task_of(r)).id for r in (a, b)]
    start = (await inst.changes()).cursor
    async with w.operator() as s:
        await _write(s, w, ta, "one")
        await tenant_checkpoint(s)
        first = await inst.changes(start)
        assert [r.report_id for r in first.reports] == [a]
        await _write(s, w, tb, "two")
        await _write(s, w, ta, "three")
        assert await _changed(inst, first.cursor) == []
    assert set(await _changed(inst, first.cursor)) == {a, b}
    assert await _unnumbered() == 0


@pytest.mark.parametrize(
    "settings",
    [
        {"app.current_org": "", "app.current_user": ""},
        {"app.current_role": "guest", "app.current_actor_kind": "ai_assistant"},
        {"app.task_write_needs_worker": "on", "app.current_worker": ""},
        {"app.current_report_source": str(uuid.uuid4())},
    ],
    ids=["no tenant", "guest agent", "needs a worker", "another source"],
)
async def test_the_commit_numbers_whatever_is_set_by_then(settings: dict[str, str]) -> None:
    w, inst = await _world_and_installation()
    rid = (await inst.file("a")).report_id
    tid = (await w.task_of(rid)).id
    start = (await inst.changes()).cursor
    async with w.operator() as s:
        await _write(s, w, tid, "one")
        for k, v in settings.items():
            await s.execute(text("SELECT set_config(:k, :v, true)"), {"k": k, "v": v})
    assert await _changed(inst, start) == [rid]
    assert await _unnumbered() == 0


async def test_a_task_purged_in_the_transaction_that_changed_it() -> None:
    w, inst = await _world_and_installation()
    other = await _paired("Other")
    a, b = [(await inst.file(n)).report_id for n in "ab"]
    gone = (await other.file("gone")).report_id
    ta, tb, tg = [(await w.task_of(r)).id for r in (a, b, gone)]
    start = (await inst.changes()).cursor
    async with w.operator() as s:
        for t in (ta, tb, tg):
            await _write(s, w, t, "x")
        await tasks_svc.soft_delete_task(
            s,
            org_id=w.op_org,
            actor_id=w.op_user,
            task_id=tg,
            expected_version=(await tasks_svc.get_task(s, org_id=w.op_org, task_id=tg)).version,
        )
        await trash_svc.purge_rows(s, task_ids=[tg], note_ids=[])
    assert await _changed(inst, start) == [a, b]
    snap = [r for r in (await other.changes()).reports if r.report_id == gone]
    assert [r.phase for r in snap] == ["wont_do"]
    assert await _unnumbered() == 0


async def test_two_sources_in_opposite_orders() -> None:
    """Rows are taken in opposite orders of source; the numbers are not."""
    w, one = await _world_and_installation()
    two = await _paired("Two")
    doing = await w.state("in_progress")
    for _ in range(6):
        r1, r2 = [(await one.file(n)).report_id for n in "ab"]
        q1, q2 = [(await two.file(n)).report_id for n in "ab"]
        c1, c2 = (await one.changes()).cursor, (await two.changes()).cursor
        ids = [[(await w.task_of(r)).id for r in pair] for pair in ((r1, q1), (q2, r2))]
        ready = asyncio.Barrier(2)

        async def move(
            pair: list[uuid.UUID], ready: asyncio.Barrier = ready, doing: uuid.UUID = doing
        ) -> None:
            async with w.operator() as s:
                for t in pair:
                    await _set(s, w, t, doing)
                await ready.wait()

        await asyncio.wait_for(asyncio.gather(*(move(p) for p in ids)), 30)
        assert set(await _changed(one, c1)) == {r1, r2}
        assert set(await _changed(two, c2)) == {q1, q2}
    assert await _unnumbered() == 0


async def test_a_reader_that_follows_the_feed_ends_with_the_truth() -> None:
    """Writers of every kind on two sources, one transaction over several
    reports at a time, some undone, while each source reads with its cursor.
    What a source last read of a report is what the report is."""
    w, one = await _world_and_installation()
    two = await _paired("Two")
    await _back_from(w, "in_progress")
    states = [await w.state("in_progress"), await w.state("todo")]
    owner = {(await i.file(f"r{n}")).report_id: i for i in (one, two) for n in range(4)}
    task = {r: (await w.task_of(r)).id for r in owner}
    rng = random.Random(83019)  # noqa: S311 - a schedule, not a secret
    bad: list[str] = []
    done = asyncio.Event()

    async def operator() -> None:
        for n in range(25):
            async with w.operator() as s:
                # In id order, as whoever moves many tasks takes them: two
                # crossing orders of tasks is another deadlock, not the feed's.
                for t in sorted(rng.sample(list(task.values()), 3)):
                    kind = rng.choice(["answer", "move", "undone", "checkpoint"])
                    try:
                        async with s.begin_nested():
                            if kind == "move":
                                await _set(s, w, t, rng.choice(states))
                            else:
                                await _write(s, w, t, f"{kind} {n}")
                            if kind == "undone":
                                raise RuntimeError
                    except (RuntimeError, DomainError):
                        pass
                    if kind == "checkpoint":
                        await tenant_checkpoint(s)
                    await asyncio.sleep(rng.random() * 0.01)

    async def reporter() -> None:
        for n in range(20):
            rid = rng.choice(list(owner))
            await owner[rid].write(rid, f"reply {n}")

    async def reader(inst: Installation) -> dict[uuid.UUID, Any]:
        last: dict[uuid.UUID, Any] = {}
        cursor = 0
        while True:
            finished = done.is_set()
            out = await inst.changes(cursor)
            assert out.cursor >= cursor
            cursor = out.cursor
            last.update({r.report_id: r for r in out.reports})
            if finished and not out.more and not out.reports:
                return last
            await asyncio.sleep(0.005)

    readers = [asyncio.create_task(reader(i)) for i in (one, two)]
    res = await asyncio.wait_for(
        asyncio.gather(
            *(operator() for _ in range(4)), *(reporter() for _ in range(2)), return_exceptions=True
        ),
        240,
    )
    bad += [f"{type(r).__name__} {str(r)[:200]}" for r in res if isinstance(r, BaseException)]
    done.set()
    seen = {k: v for r in await asyncio.gather(*readers) for k, v in r.items()}
    for rid, inst in owner.items():
        now = next(r for r in (await inst.changes()).reports if r.report_id == rid)
        if json.loads(seen[rid].model_dump_json()) != json.loads(now.model_dump_json()):
            bad.append(f"{rid}: the source's copy is stale")
    assert not bad, bad[:5]
    assert await _unnumbered() == 0


async def test_an_answer_does_not_wait_for_a_long_turn_on_another_report() -> None:
    w, inst = await _world_and_installation()
    a, b = [(await inst.file(n)).report_id for n in "ab"]
    ta, tb = [(await w.task_of(r)).id for r in (a, b)]
    async with w.operator() as s:
        await _write(s, w, ta, "held")
        await asyncio.wait_for(_answer(w, tb, "now"), 5)
