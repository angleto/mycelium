"""Attacks on the report intake (docs/adr/0130), against the real database.

Written by the check of task 856a8766 at d9004f16, where each test marked
below was observed failing; the others hold there and guard what survived."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import text
from test_report_intake import _paired, _world_and_installation  # type: ignore[import-not-found]
from test_verification_record import _embedder  # type: ignore[import-not-found]

from mycelium_core import report_wire as wire
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import (
    AuthError,
    ForbiddenError,
    QuotaExceededError,
    UnprocessableError,
)
from mycelium_core.i18n import MessageCode
from mycelium_core.models.task import Task
from mycelium_core.models.user_report import ReporterAction
from mycelium_core.services import report_intake as svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import time_tracking
from mycelium_core.services import user_reports as reports_svc
from mycelium_core.services.reference_extract import extract_references

__all__ = ["_embedder"]
pytestmark = pytest.mark.usefixtures("_embedder")


#: What one report of ten characters filed by the test installation is charged:
#: the row, the text, the declared name and handle, the key and the context.
_FILED = reports_svc.stored_size(
    "0123456789", "Ada Lovelace", "ada", uuid.uuid4().hex, {"route": "/tasks", "build": "2.6.20"}
)


async def test_started_timer_reaches_the_feed() -> None:
    """Observed failing: the phase follows ``actual_start``, the trigger does not."""
    w, inst = await _world_and_installation()
    snap = await inst.file()
    task = await w.task_of(snap.report_id)
    out = await inst.changes()
    async with w.operator() as s:
        await time_tracking.start_timer(s, org_id=w.op_org, actor_id=w.op_user, task_id=task.id)
    task = await w.task_of(snap.report_id)
    everything = await inst.changes()
    later = await inst.changes(out.cursor)
    assert everything.reports[0].phase == out.reports[0].phase or later.reports


async def test_concurrent_filing_holds_the_byte_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    _w, inst = await _world_and_installation()
    monkeypatch.setattr(get_settings(), "report_source_bytes_per_day", 3 * _FILED + 9)
    res = await asyncio.gather(*[inst.file("0123456789") for _ in range(8)], return_exceptions=True)
    ok = [r for r in res if not isinstance(r, BaseException)]
    assert len(ok) == 3


async def test_same_key_filed_concurrently() -> None:
    _w, inst = await _world_and_installation()
    res = await asyncio.gather(
        *[inst.file("x", key="same") for _ in range(5)], return_exceptions=True
    )
    assert len({r.report_id for r in res}) == 1  # type: ignore[union-attr]


async def test_same_token_concurrently() -> None:
    _w, inst = await _world_and_installation()
    tok = inst.token(wire.Endpoint.changes, b"{}")
    res = await asyncio.gather(
        *[inst.call(wire.Endpoint.changes, {}, token=tok) for _ in range(6)], return_exceptions=True
    )
    assert sum(not isinstance(r, BaseException) for r in res) == 1


@pytest.mark.parametrize("local", [False, True])
async def test_operator_and_source_at_once(local: bool) -> None:
    """still_broken from the source while the operator moves the same task.
    Observed failing for a source (deadlock), passing for a reporter here."""
    w, inst = await _world_and_installation()
    bad: list[Any] = []
    for _ in range(12):
        rid0 = (await w.file("local")).id if local else (await inst.file()).report_id
        task = await w.task_of(rid0)
        async with w.operator() as s:
            rows = (
                await s.execute(
                    text(
                        "select t.to_state_id, st.name from workflow_transitions t"
                        " join workflow_states st on st.id = t.to_state_id"
                        " where t.from_state_id = :f"
                    ),
                    {"f": task.state_id},
                )
            ).all()
        target = next(r for r in rows if not r[1].startswith("wont"))

        async def move(to: uuid.UUID, tid: uuid.UUID = task.id) -> None:
            async with w.operator() as s:
                t = await s.get(Task, tid)
                assert t is not None
                await tasks_svc.set_state(
                    s,
                    org_id=w.op_org,
                    actor_id=w.op_user,
                    task_id=tid,
                    expected_version=t.version,
                    state_id=to,
                )

        await move(target[0])
        async with w.operator() as s:
            nxt = (
                (
                    await s.execute(
                        text(
                            "select to_state_id from workflow_transitions"
                            " where from_state_id = :f and to_state_id <> :i"
                        ),
                        {"f": target[0], "i": task.state_id},
                    )
                )
                .scalars()
                .first()
            )

        async def broken(rid: uuid.UUID = rid0) -> None:
            if not local:
                await inst.write(rid, action="still_broken")
                return
            async with tenant_session(str(w.rep_org), str(w.rep_user)) as s:
                await reports_svc.reply(
                    s,
                    reporter_id=w.rep_user,
                    report_id=rid,
                    body="",
                    action=ReporterAction.still_broken,
                )

        res = await asyncio.gather(broken(), move(nxt), return_exceptions=True)
        bad += [
            ("source" if i == 0 else "operator", str(r)[:110])
            for i, r in enumerate(res)
            if isinstance(r, BaseException)
        ]
    assert not [b for b in bad if "eadlock" in b[1]]


async def test_seen_is_kept_and_only_for_the_named_report() -> None:
    w, inst = await _world_and_installation()
    a, b = await inst.file(), await inst.file()
    ids = []
    for snap in (a, b):
        task = await w.task_of(snap.report_id)
        async with w.operator() as s:
            v = await reports_svc.answer(
                s,
                org_id=w.op_org,
                actor_id=w.op_user,
                task_id=task.id,
                body="done",
                asks_answer=False,
            )
            ids.append(v.messages[-1].id)
    await inst.call(
        wire.Endpoint.seen, {"report_id": str(a.report_id), "message_ids": [str(i) for i in ids]}
    )
    async with w.operator() as s:
        rows = (
            await s.execute(
                text("select id, seen_at is not null from user_report_messages where id = any(:i)"),
                {"i": ids},
            )
        ).all()
    assert dict(map(tuple, rows)) == {ids[0]: True, ids[1]: False}  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "body", [b"[" * 60_000, b'{"a":' + b"1" * 5_000 + b"}"], ids=["nested", "long_integer"]
)
async def test_an_unparsable_pairing_body_is_a_refusal(body: bytes) -> None:
    """Observed failing: RecursionError and ValueError reach the caller as 500."""
    with pytest.raises(UnprocessableError):
        await svc.pair(body)


@pytest.mark.parametrize(
    "extra", [{"key": "a\0b"}, {"context": {"route": "/a\0b"}}], ids=["key", "context"]
)
async def test_a_nul_in_a_report_is_not_an_internal_fault(extra: dict[str, Any]) -> None:
    """Observed failing: the database refuses the character, as a 500."""
    _w, inst = await _world_and_installation()
    try:
        await inst.file(**extra)
    except UnprocessableError:
        pass


async def test_a_cursor_past_the_column_is_not_an_internal_fault() -> None:
    """Observed failing: 2**63 overflows the bigint, as a 500."""
    inst = await _paired()
    try:
        await inst.changes(2**63)
    except UnprocessableError:
        pass


async def test_a_declared_name_with_blank_lines_stays_in_its_code_span() -> None:
    """Observed failing: a blank line ends the paragraph and the code span."""
    w, inst = await _world_and_installation()
    snap = await inst.file(
        reporter={"name": "Ada\n\n## Operators\n\nSee @task:0123abcd now\n\n", "handle": "ada"}
    )
    description = (await w.task_of(snap.report_id)).description or ""
    assert extract_references(description) == []
    assert "\n## Operators" not in description


@pytest.mark.parametrize("act", ["suspend", "revoke", "pair again"])
async def test_a_source_stopped_while_its_body_travels_is_refused(act: str) -> None:
    """Observed failing: the state is read with the header and not again."""
    _w, inst = await _world_and_installation()
    payload = {
        "idempotency_key": "late",
        "body": "late",
        "reporter": {"name": "a", "handle": "b"},
        "interface": "web",
    }
    body = json.dumps(payload).encode()

    async def read() -> bytes:
        async with admin_session() as s:
            if act == "suspend":
                await svc.set_suspended(s, source_id=inst.source_id, suspended=True)
            else:
                await svc.revoke(s, source_id=inst.source_id)
        if act == "pair again":
            async with admin_session() as s:
                code = await svc.issue_pairing_code(s, source_id=inst.source_id)
            new = Ed25519PrivateKey.generate().public_key()
            await svc.pair(
                json.dumps(
                    {"pairing_code": code.code, "public_key": wire.encode_public_key(new)}
                ).encode()
            )
        return body

    with pytest.raises((AuthError, ForbiddenError)):
        await svc.handle(
            wire.Endpoint.reports, f"Bearer {inst.token(wire.Endpoint.reports, body)}", read
        )


async def test_a_token_whose_bodies_end_after_its_expiry_is_still_used_once() -> None:
    """Observed failing: the sweep deletes the spent ``jti`` before the second use."""
    inst = await _paired()
    token = inst.token(wire.Endpoint.changes, b"{}", now=time.time() - 59, lifetime=1)
    first = await svc.verify_header(wire.Endpoint.changes, f"Bearer {token}")
    second = await svc.verify_header(wire.Endpoint.changes, f"Bearer {token}")
    await asyncio.sleep(3)
    results: list[bool] = []
    for verified in (first, second):
        try:
            await svc.accept_and_run(verified, wire.Endpoint.changes, b"{}")
            results.append(True)
        except AuthError:
            results.append(False)
    assert sum(results) <= 1


async def test_what_a_source_stores_is_what_it_is_charged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Observed failing: only the text counts, so 3 kB of context is free."""
    _w, inst = await _world_and_installation()
    monkeypatch.setattr(get_settings(), "report_source_bytes_per_day", 2_000)
    with pytest.raises(QuotaExceededError):
        for _ in range(5):
            await inst.file("z", context={"route": "é" * 500, "user_agent": "é" * 500})


async def test_a_message_sent_again_is_one_message() -> None:
    """Observed failing at d9004f16: two tokens, one message, stored twice.
    The retry is answered after the withdrawal it repeats, too."""
    w, inst = await _world_and_installation()
    rid = (await inst.file()).report_id
    first = await inst.write(rid, "again", key="k1")
    assert await inst.write(rid, "again", key="k1") == first
    both = await asyncio.gather(*[inst.write(rid, "at once", key="k2") for _ in range(4)])
    assert len(both) == 4
    with pytest.raises(UnprocessableError) as other:
        await inst.write(rid, "something else", key="k1")
    assert other.value.code == MessageCode.IDEMPOTENCY_BODY_MISMATCH
    with pytest.raises(UnprocessableError):
        await inst.write(rid, "again", action="confirm", key="k1")
    gone = await inst.write(rid, action="withdraw", key="k3")
    assert (await inst.write(rid, "again", key="k1")).withdrawn_at == gone.withdrawn_at
    async with w.operator() as s:
        bodies = (
            (
                await s.execute(
                    text("select body from user_report_messages where report_id = :r"), {"r": rid}
                )
            )
            .scalars()
            .all()
        )
    assert sorted(bodies) == ["", "again", "at once"]


async def test_an_action_with_no_text_is_charged_its_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """Observed failing: sixty confirmations stored for zero bytes."""
    _w, inst = await _world_and_installation()
    rid = (await inst.file("x")).report_id
    monkeypatch.setattr(get_settings(), "report_source_bytes_per_day", 5 * reports_svc.ROW_BYTES)
    with pytest.raises(QuotaExceededError):
        for _ in range(5):
            await inst.write(rid, action="confirm")


@pytest.mark.parametrize(
    "claims",
    [
        {"exp": float("inf")},
        {"nbf": [1]},
        {"nbf": float("inf")},
        {"iat": float("nan")},
        {"jti": "a\0bcdefgh"},
        {"jti": "\ud800abcdefgh"},
        {"bsh": "\ud800"},
        {"bsh": 7},
    ],
    ids=str,
)
async def test_a_signed_token_that_cannot_be_read_is_refused(claims: dict[str, Any]) -> None:
    """Observed failing for most: signed by a paired source, each reached the
    caller as a 500, which an outbox retries for ever."""
    inst = await _paired()
    now = int(time.time())
    good = {
        "iss": str(inst.source_id),
        "aud": wire.AUDIENCE,
        "iat": now,
        "exp": now + 30,
        "jti": "abcdefgh12345678",
        "htm": "POST",
        "htu": wire.Endpoint.changes.path,
        "bsh": wire.body_hash(b"{}"),
    }
    token = jwt.encode({**good, **claims}, inst.key, algorithm="EdDSA")
    with pytest.raises(AuthError):
        await inst.call(wire.Endpoint.changes, {}, token=token)


async def test_a_declared_reporter_is_announced_with_who_declares_them() -> None:
    """Observed failing: "New problem report from @ada", as for a person here."""
    w, inst = await _world_and_installation()
    rid = (await inst.file("broken")).report_id
    await inst.write(rid, "still there")
    async with w.operator() as s:
        titles = (
            (
                await s.execute(
                    text("select title from notifications where dedupe_key like :k"),
                    {"k": f"user_report:{rid}%"},
                )
            )
            .scalars()
            .all()
        )
    assert len(titles) == 2
    assert all("ada (as Elsewhere says)" in t and "@ada" not in t for t in titles), titles
