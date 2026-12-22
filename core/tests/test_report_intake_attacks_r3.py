"""Third check of the signed channel (docs/adr/0130), at 5433e479, against the
real database. Each docstring says what was observed there."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from test_report_intake import (  # type: ignore[import-not-found]
    _paired,
    _source,
    _world_and_installation,
)
from test_verification_record import _embedder  # type: ignore[import-not-found]

from mycelium_core import report_wire as wire
from mycelium_core.db import admin_session
from mycelium_core.errors import ConflictError, DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import report_intake as svc
from mycelium_core.services import user_reports as reports_svc

__all__ = ["_embedder"]
pytestmark = pytest.mark.usefixtures("_embedder")


async def _named_world(name: str) -> tuple[Any, Any]:
    w, _ = await _world_and_installation()
    return w, await _paired(name)


@pytest.mark.parametrize(
    ("source", "handle", "first_line"),
    [("S" * 120, "h" * 120, "t" * 120), ("S" * 50, "h" * 80, "t" * 120)],
    ids=["every bound", "moderate"],
)
async def test_the_longest_names_the_wire_admits_can_be_filed(
    source: str, handle: str, first_line: str
) -> None:
    """Observed failing with every bound: the notification's title passes the
    300 characters of its column and the filing is answered 500, for ever."""
    _w, inst = await _named_world(source)
    snap = await inst.file(first_line, reporter={"name": "N" * 200, "handle": handle})
    assert snap.report_id


async def test_the_longest_names_can_write_a_message() -> None:
    """Observed failing: the filing itself, with a 90-character source and a
    60-character handle, is answered 500."""
    _w, inst = await _named_world("S" * 90)
    snap = await inst.file("t" * 120, reporter={"name": "N", "handle": "h" * 60})
    await inst.write(snap.report_id, "still there")


def _errs(res: list[Any]) -> list[str]:
    return [repr(r)[:140] for r in res if isinstance(r, BaseException)]


@pytest.mark.parametrize("what", ["answer", "withdraw_question", "read"])
async def test_operator_writing_and_source_writing_at_once(what: str) -> None:
    w, inst = await _world_and_installation()
    bad: list[str] = []
    for i in range(40):
        rid = (await inst.file(f"r{i}")).report_id
        task = await w.task_of(rid)
        async with w.operator() as s:
            v = await reports_svc.answer(
                s, org_id=w.op_org, actor_id=w.op_user, task_id=task.id, body="q", asks_answer=True
            )
        mid = v.messages[-1].id

        async def op(tid: uuid.UUID = task.id, mid: uuid.UUID = mid, i: int = i) -> None:
            await asyncio.sleep((i % 10) * 0.003)
            async with w.operator() as s:
                kw = {"org_id": w.op_org, "actor_id": w.op_user, "task_id": tid}
                if what == "answer":
                    await reports_svc.answer(s, **kw, body="again", asks_answer=False)
                elif what == "read":
                    await reports_svc.read_for_task(s, **kw)
                else:
                    await reports_svc.withdraw_question(s, **kw, message_id=mid)

        res = await asyncio.gather(inst.write(rid, "reply"), op(), return_exceptions=True)
        bad += [e for e in _errs(list(res)) if "eadlock" in e]
    assert not bad, (len(bad), bad[:2])


async def test_malformed_values_never_fault() -> None:
    """Every signed endpoint and pairing, one odd value at a time."""
    _w, inst = await _world_and_installation()
    rid = str((await inst.file()).report_id)
    odd: list[Any] = [
        None,
        True,
        0,
        -1,
        1.5,
        2**63 - 1,
        2**63,
        -(2**64),
        1e308,
        "",
        " ",
        "\0",
        "\ud800",
        "\udfff\ud800",
        "\u202e",
        "\u2028",
        "\uffff",
        "\U0010ffff",
        "🦄" * 60,
        "`" * 90,
        "a" * 20_000,
        [],
        [None],
        {},
        {"a": 1},
        [[[]]],
        "NaN",
        "9" * 400,
        "00000000-0000-0000-0000-000000000000",
        rid,
        [rid],
        [rid] * 101,
        "١x٢",  # noqa: RUF001 - a digit of another script is the value under test
        "1x1\n",
        "{}",
        "%s",
        "';--",
    ]
    rep = {"name": "a", "handle": "b"}
    bases: dict[wire.Endpoint, dict[str, Any]] = {
        wire.Endpoint.reports: {
            "idempotency_key": "k",
            "body": "b",
            "reporter": rep,
            "interface": "web",
            "context": {"route": "/", "viewport": "1x1", "user_agent": "u", "build": "b"},
        },
        wire.Endpoint.messages: {
            "idempotency_key": "k",
            "report_id": rid,
            "body": "b",
            "action": None,
            "author": rep,
        },
        wire.Endpoint.seen: {"report_id": rid, "message_ids": [rid]},
        wire.Endpoint.changes: {"after": 0, "limit": 5},
    }
    faults: list[tuple[str, str, str, str]] = []
    n = 0

    async def go(ep: wire.Endpoint, path: str, value: Any, payload: Any) -> None:
        nonlocal n
        n += 1
        try:
            if ep is wire.Endpoint.pair:
                await svc.pair(json.dumps(payload).encode())
            else:
                await inst.call(ep, payload)
        except DomainError:
            pass
        except Exception as exc:
            faults.append((ep.value, path, repr(value)[:30], repr(exc)[:200]))

    for ep, base in bases.items():
        for v in odd:
            await go(ep, "$", v, v)
            for k, sub in base.items():
                fresh = {**base}
                if "idempotency_key" in base:
                    fresh["idempotency_key"] = uuid.uuid4().hex
                await go(ep, k, v, {**fresh, k: v})
                if isinstance(sub, dict):
                    for kk in sub:
                        await go(ep, f"{k}.{kk}", v, {**fresh, k: {**sub, kk: v}})
    pair = {
        "pairing_code": "ABCD1234",
        "public_key": inst.public_key,
        "client": {"system": "a", "instance": "b", "build": "c"},
    }
    for v in odd:
        await go(wire.Endpoint.pair, "$", v, v)
        for k in pair:
            await go(wire.Endpoint.pair, k, v, {**pair, k: v})
        for kk in ("system", "instance", "build"):
            _i, code = await _source()
            await go(
                wire.Endpoint.pair,
                f"client.{kk}",
                v,
                {**pair, "pairing_code": code, "client": {kk: v}},
            )
    assert n > 700
    assert not faults, (len(faults), faults[:6])


async def test_one_token_in_every_order() -> None:
    _w, inst = await _world_and_installation()
    tok = inst.token(wire.Endpoint.changes, b"{}")
    ok = 0
    vs = [await svc.verify_header(wire.Endpoint.changes, f"Bearer {tok}") for _ in range(4)]
    for order in (vs, vs[::-1]):
        res = await asyncio.gather(
            *[svc.accept_and_run(v, wire.Endpoint.changes, b"{}") for v in order],
            return_exceptions=True,
        )
        ok += sum(not isinstance(r, BaseException) for r in res)
    # A wrong body first does not burn it, a refused one never runs.
    tok2 = inst.token(wire.Endpoint.changes, b"{}")
    for sent, want in ((b"{ }", False), (b"{}", True), (b"{}", False)):
        try:
            await inst.call(wire.Endpoint.changes, {}, token=tok2, sent=sent)
            got = True
        except DomainError:
            got = False
        assert got is want
    assert ok == 1


async def test_a_token_at_the_edge_of_its_life_many_at_once() -> None:
    inst = await _paired()
    tok = inst.token(wire.Endpoint.changes, b"{}", now=time.time() - 56, lifetime=1)
    vs = [await svc.verify_header(wire.Endpoint.changes, f"Bearer {tok}") for _ in range(30)]

    async def one(i: int, v: svc.Verified) -> bool:
        await asyncio.sleep(i * 0.2)
        try:
            await svc.accept_and_run(v, wire.Endpoint.changes, b"{}")
        except DomainError:
            return False
        return True

    assert sum(await asyncio.gather(*[one(i, v) for i, v in enumerate(vs)])) <= 1


async def test_a_suspension_that_returned_admits_nothing_more() -> None:
    """Suspend while eight filings run: nothing is filed after it commits."""
    w, inst = await _world_and_installation()
    for _ in range(6):
        jobs = [asyncio.create_task(inst.file("x")) for _ in range(8)]
        await asyncio.sleep(0.05)
        async with admin_session() as s:
            await svc.set_suspended(s, source_id=inst.source_id, suspended=True)
        async with admin_session() as s:
            at = (await s.execute(text("select clock_timestamp()"))).scalar_one()
        await asyncio.gather(*jobs, return_exceptions=True)
        async with w.operator() as s:
            late = (
                await s.execute(
                    text(
                        "select count(*) from user_reports where source_id = :s and created_at > :t"
                    ),
                    {"s": inst.source_id, "t": at},
                )
            ).scalar_one()
        assert late == 0
        async with admin_session() as s:
            await svc.set_suspended(s, source_id=inst.source_id, suspended=False)


async def test_what_is_charged_covers_the_row() -> None:
    w, inst = await _world_and_installation()
    snap = await inst.file(
        "z",
        key="k" * 200,
        reporter={"name": "é" * 200, "handle": "é" * 120},
        context={"route": "é" * 500, "user_agent": "é" * 500, "build": "é" * 100},
    )
    await inst.write(snap.report_id, action="confirm", key="m" * 200)
    async with w.operator() as s:
        rows = (
            await s.execute(
                text(
                    "select 'report', stored_bytes, pg_column_size(r.*) from user_reports r"
                    " where id = :i"
                    " union all select 'message', stored_bytes, pg_column_size(m.*)"
                    " from user_report_messages m where report_id = :i"
                ),
                {"i": snap.report_id},
            )
        ).all()
    assert all(charged >= stored for _, charged, stored in rows), rows


@pytest.mark.parametrize("first", ["source", "operator"])
@pytest.mark.parametrize("what", ["answer", "withdraw_question", "move"])
async def test_both_write_while_the_feed_is_busy(what: str, first: str) -> None:
    """A transaction that wrote on ANOTHER report of the source stays open.
    Meanwhile the source answers a question and the operator writes on the
    same report: neither may be undone, nor wait for it.

    An answer that came first closes the question, so withdrawing it then is
    refused by that name. While the open transaction still held the source's
    lock, the answer waited uncommitted and the operator saw a question that
    was already answered."""
    w, inst = await _world_and_installation()
    other = (await inst.file("other")).report_id
    bad: list[str] = []
    answered_first = what == "withdraw_question" and first == "source"
    for i in range(5):
        rid = (await inst.file(f"r{i}")).report_id
        task = await w.task_of(rid)
        async with w.operator() as s:
            v = await reports_svc.answer(
                s, org_id=w.op_org, actor_id=w.op_user, task_id=task.id, body="q", asks_answer=True
            )
        mid = v.messages[-1].id

        async def busy() -> None:
            async with w.operator() as s:
                await s.execute(
                    text("update user_reports set updated_at = now() where id = :i"), {"i": other}
                )
                await asyncio.sleep(0.8)

        async def op(tid: uuid.UUID = task.id, mid: uuid.UUID = mid) -> None:
            await asyncio.sleep(0.45 if first == "source" else 0.15)
            async with w.operator() as s:
                kw = {"org_id": w.op_org, "actor_id": w.op_user, "task_id": tid}
                if what == "answer":
                    await reports_svc.answer(s, **kw, body="again", asks_answer=False)
                elif what == "withdraw_question":
                    await reports_svc.withdraw_question(s, **kw, message_id=mid)
                else:
                    await s.execute(
                        text("update tasks set actual_start = now() where id = :i"), {"i": tid}
                    )

        async def src(rid: uuid.UUID = rid) -> None:
            await asyncio.sleep(0.15 if first == "source" else 0.45)
            await inst.write(rid, "reply")

        res = await asyncio.gather(src(), op(), busy(), return_exceptions=True)
        bad += [
            f"{who}: {r!r}"[:130]
            for who, r in zip(("source", "operator", "busy"), res, strict=True)
            if isinstance(r, BaseException) and not (who == "operator" and answered_first)
        ]
        if answered_first:
            assert isinstance(res[1], ConflictError), res[1]
            assert res[1].code is MessageCode.REPORT_QUESTION_NOT_OPEN
    assert not bad, (len(bad), bad[:3])


async def test_a_question_withdrawn_while_it_is_answered() -> None:
    """An answer on its way closes the question first: the withdrawal behind
    it waits and is refused, as one that comes after is. A third transaction
    holds the question until both are on their way to it. Observed failing on
    2026-12-21 with the withdrawal taking no row before it read the question:
    it reported a question withdrawn that the reporter had just answered."""
    w, inst = await _world_and_installation()
    rid = (await inst.file("r")).report_id
    task = await w.task_of(rid)
    async with w.operator() as s:
        v = await reports_svc.answer(
            s, org_id=w.op_org, actor_id=w.op_user, task_id=task.id, body="q", asks_answer=True
        )
    mid = v.messages[-1].id

    async def withdraw() -> None:
        async with w.operator() as s:
            await reports_svc.withdraw_question(
                s, org_id=w.op_org, actor_id=w.op_user, task_id=task.id, message_id=mid
            )

    async with w.operator() as s:
        await s.execute(
            text("select 1 from user_report_messages where id = :i for no key update"), {"i": mid}
        )
        first = asyncio.create_task(inst.write(rid, "reply"))
        await asyncio.sleep(0.6)
        second = asyncio.create_task(withdraw())
        await asyncio.sleep(0.6)
        assert not first.done() and not second.done()
    got = await asyncio.gather(first, second, return_exceptions=True)
    assert not isinstance(got[0], BaseException), got[0]
    assert isinstance(got[1], ConflictError), got[1]
    assert got[1].code is MessageCode.REPORT_QUESTION_NOT_OPEN


async def test_a_retitled_task_still_takes_a_message() -> None:
    """Observed failing: a title may be 300 characters, and the notification of
    the message puts words before it."""
    w, inst = await _world_and_installation()
    rid = (await inst.file("x")).report_id
    task = await w.task_of(rid)
    async with w.operator() as s:
        await s.execute(
            text("update tasks set title = :t where id = :i"), {"t": "t" * 260, "i": task.id}
        )
    await inst.write(rid, "still there")
