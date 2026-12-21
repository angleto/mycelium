"""Another installation reports here over a signed channel (docs/adr/0130
decisions 14-17, 21; migration 0110), against the real database.

The client is the wire module's own signer with a key generated here, as the
reporting installation's would be: nothing of the channel is a double.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import BaseModel
from sqlalchemy import func, select, text
from test_user_reports import _World, _world  # type: ignore[import-not-found]
from test_verification_record import _embedder  # type: ignore[import-not-found]

from mycelium_core import report_wire as wire
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session
from mycelium_core.errors import (
    AuthError,
    ForbiddenError,
    NotFoundError,
    QuotaExceededError,
    UnprocessableError,
)
from mycelium_core.i18n import MessageCode
from mycelium_core.models.notification import Notification
from mycelium_core.models.report_source import ReportSource
from mycelium_core.models.user_report import UserReport
from mycelium_core.services import report_intake as svc
from mycelium_core.services import user_reports as reports_svc

__all__ = ["_embedder"]

pytestmark = pytest.mark.usefixtures("_embedder")


def _reader(body: bytes) -> Callable[[], Awaitable[bytes]]:
    async def read() -> bytes:
        return body

    return read


def _bytes(payload: dict[str, Any] | None) -> bytes:
    return b"" if payload is None else json.dumps(payload).encode()


class Installation:
    """The reporting side: its key, and the calls it signs."""

    def __init__(self) -> None:
        self.key = Ed25519PrivateKey.generate()
        self.source_id: uuid.UUID | None = None

    @property
    def public_key(self) -> str:
        return wire.encode_public_key(self.key.public_key())

    async def pair(self, code: str) -> wire.PairOut:
        out = await svc.pair(
            _bytes(
                {
                    "pairing_code": code,
                    "public_key": self.public_key,
                    "client": {"system": "mycelium", "instance": "elsewhere", "build": "2.6.20"},
                }
            )
        )
        self.source_id = out.source_id
        return out

    def token(self, endpoint: wire.Endpoint, body: bytes, **kw: Any) -> str:
        assert self.source_id is not None
        return wire.sign(self.key, source_id=self.source_id, endpoint=endpoint, body=body, **kw)

    async def call(
        self,
        endpoint: wire.Endpoint,
        payload: dict[str, Any] | None = None,
        *,
        token: str | None = None,
        sent: bytes | None = None,
        **kw: Any,
    ) -> BaseModel:
        body = _bytes(payload)
        bearer = token or self.token(endpoint, body, **kw)
        return await svc.handle(
            endpoint, f"Bearer {bearer}", _reader(sent if sent is not None else body)
        )

    async def file(self, body: str = "Export breaks\nsteps", **extra: Any) -> wire.ReportSnapshot:
        payload = {
            "idempotency_key": extra.pop("key", uuid.uuid4().hex),
            "body": body,
            "reporter": {"name": "Ada Lovelace", "handle": "ada"},
            "interface": "web",
            "context": {"route": "/tasks", "build": "2.6.20"},
            **extra,
        }
        out = await self.call(wire.Endpoint.reports, payload)
        assert isinstance(out, wire.ReportSnapshot)
        return out

    async def write(
        self,
        report_id: uuid.UUID,
        body: str = "",
        action: str | None = None,
        key: str | None = None,
    ) -> wire.ReportSnapshot:
        out = await self.call(
            wire.Endpoint.messages,
            {
                "idempotency_key": key or str(uuid.uuid4()),
                "report_id": str(report_id),
                "body": body,
                "action": action,
                "author": {"name": "Ada Lovelace", "handle": "ada"},
            },
        )
        assert isinstance(out, wire.ReportSnapshot)
        return out

    async def changes(self, after: int = 0) -> wire.ChangesOut:
        out = await self.call(wire.Endpoint.changes, {"after": after})
        assert isinstance(out, wire.ChangesOut)
        return out


async def _source(name: str = "Elsewhere") -> tuple[uuid.UUID, str]:
    async with admin_session() as s:
        view = await svc.create_source(s, name=name, actor_id=None)
        code = await svc.issue_pairing_code(s, source_id=view.id)
    return view.id, code.code


async def _paired(name: str = "Elsewhere") -> Installation:
    _id, code = await _source(name)
    inst = Installation()
    await inst.pair(code)
    return inst


async def _world_and_installation() -> tuple[_World, Installation]:
    w = await _world()
    return w, await _paired()


# ---------------------------------------------------------------------------
# Pairing


async def test_pairing_stores_a_digest_and_works_once() -> None:
    source_id, code = await _source()
    async with admin_session() as s:
        stored = (
            await s.execute(
                select(ReportSource.pairing_code_digest).where(ReportSource.id == source_id)
            )
        ).scalar_one()
    assert stored is not None and code.encode() not in stored
    inst = Installation()
    # Typed the way a person reads it out: lower case, a dash in the middle.
    out = await inst.pair(f"{code[:4].lower()}-{code[4:].lower()}")
    raw = wire.decode_public_key(inst.public_key)
    assert out.key_fingerprint == wire.fingerprint(raw)
    assert out.source_id == source_id
    async with admin_session() as s:
        row = (
            await s.execute(select(ReportSource).where(ReportSource.id == source_id))
        ).scalar_one()
    assert (row.status, row.pairing_code_digest, row.public_key) == ("active", None, raw)
    assert row.client_info == {"system": "mycelium", "instance": "elsewhere", "build": "2.6.20"}
    with pytest.raises(AuthError) as exc:
        await Installation().pair(code)
    assert exc.value.code == MessageCode.REPORT_INTAKE_PAIRING_INVALID


async def test_an_expired_or_wrong_code_and_a_bad_key_are_refused() -> None:
    source_id, code = await _source()
    with pytest.raises(AuthError):
        await Installation().pair("ZZZZZZZZ")
    with pytest.raises(UnprocessableError) as bad_key:
        await svc.pair(_bytes({"pairing_code": code, "public_key": "AAAA"}))
    assert bad_key.value.code == MessageCode.REPORT_INTAKE_KEY_INVALID
    async with admin_session() as s:
        await s.execute(
            text(
                "UPDATE report_sources SET pairing_expires_at = now() - interval '1 second'"
                " WHERE id = :i"
            ),
            {"i": source_id},
        )
    with pytest.raises(AuthError):
        await Installation().pair(code)


async def test_past_the_failure_budget_every_pending_code_is_voided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with admin_session() as s:
        await s.execute(text("DELETE FROM auth_throttle"))
    monkeypatch.setattr(get_settings(), "report_pairing_failures_per_hour", 3)
    _source_id, code = await _source()
    for _ in range(3):
        with pytest.raises(AuthError):
            await Installation().pair("WRONGCOD")
    # The right code, after the budget: voided, answered like a wrong one.
    with pytest.raises(AuthError):
        await Installation().pair(code)


# ---------------------------------------------------------------------------
# Tokens


async def test_a_token_bound_to_another_request_is_refused() -> None:
    """Observed failing on 2026-12-21, one mutation at a time, with the
    signature not verified, the lifetime bound removed, the method and path
    not compared, and the body's hash not compared. Restored, it passes."""
    w, inst = await _world_and_installation()
    del w
    source_id = inst.source_id
    assert source_id is not None
    body = _bytes({"after": 0})
    cases: dict[str, tuple[wire.Endpoint, str, bytes]] = {
        "another key": (
            wire.Endpoint.changes,
            wire.sign(
                Ed25519PrivateKey.generate(),
                source_id=source_id,
                endpoint=wire.Endpoint.changes,
                body=body,
            ),
            body,
        ),
        "another endpoint": (wire.Endpoint.changes, inst.token(wire.Endpoint.seen, body), body),
        "another body": (
            wire.Endpoint.changes,
            inst.token(wire.Endpoint.changes, body),
            _bytes({"after": 5}),
        ),
        "too long a life": (
            wire.Endpoint.changes,
            inst.token(wire.Endpoint.changes, body, lifetime=600),
            body,
        ),
        "expired": (
            wire.Endpoint.changes,
            inst.token(wire.Endpoint.changes, body, now=time.time() - 1000),
            body,
        ),
        "another audience": (
            wire.Endpoint.changes,
            jwt.encode(
                {
                    "iss": str(inst.source_id),
                    "aud": "somewhere-else",
                    "iat": int(time.time()),
                    "exp": int(time.time()) + 60,
                    "jti": uuid.uuid4().hex,
                    "htm": "POST",
                    "htu": wire.Endpoint.changes.path,
                    "bsh": wire.body_hash(body),
                },
                inst.key,
                algorithm="EdDSA",
            ),
            body,
        ),
        "an unknown source": (
            wire.Endpoint.changes,
            wire.sign(inst.key, source_id=uuid.uuid4(), endpoint=wire.Endpoint.changes, body=body),
            body,
        ),
    }
    for name, (endpoint, token, sent) in cases.items():
        with pytest.raises(AuthError) as exc:
            await svc.handle(endpoint, f"Bearer {token}", _reader(sent))
        assert exc.value.code == MessageCode.REPORT_INTAKE_TOKEN_INVALID, name
    # The control: the same call, signed for itself, is accepted.
    assert isinstance(await inst.changes(), wire.ChangesOut)


async def test_a_token_is_accepted_once() -> None:
    """Observed failing on 2026-12-21 with the ``jti`` not spent."""
    _w, inst = await _world_and_installation()
    body = _bytes({"after": 0})
    token = inst.token(wire.Endpoint.changes, body)
    await svc.handle(wire.Endpoint.changes, f"Bearer {token}", _reader(body))
    with pytest.raises(AuthError):
        await svc.handle(wire.Endpoint.changes, f"Bearer {token}", _reader(body))


async def test_a_suspended_source_is_refused_after_its_signature_and_a_revoked_one_is_told() -> (
    None
):
    """Observed failing on 2026-12-21 with the suspension not checked."""
    _w, inst = await _world_and_installation()
    assert inst.source_id is not None
    async with admin_session() as s:
        await svc.set_suspended(s, source_id=inst.source_id, suspended=True)
    with pytest.raises(ForbiddenError) as exc:
        await inst.changes()
    assert exc.value.code == MessageCode.REPORT_INTAKE_SOURCE_SUSPENDED
    # Without its key, nobody learns that the source is suspended.
    body = _bytes({"after": 0})
    forged = wire.sign(
        Ed25519PrivateKey.generate(),
        source_id=inst.source_id,
        endpoint=wire.Endpoint.changes,
        body=body,
    )
    with pytest.raises(AuthError) as forged_exc:
        await svc.handle(wire.Endpoint.changes, f"Bearer {forged}", _reader(body))
    assert forged_exc.value.code == MessageCode.REPORT_INTAKE_TOKEN_INVALID
    async with admin_session() as s:
        await svc.set_suspended(s, source_id=inst.source_id, suspended=False)
    assert isinstance(await inst.changes(), wire.ChangesOut)
    async with admin_session() as s:
        await svc.revoke(s, source_id=inst.source_id)
    with pytest.raises(AuthError) as revoked:
        await inst.changes()
    assert revoked.value.code == MessageCode.REPORT_INTAKE_SOURCE_REVOKED


async def test_the_body_is_not_read_when_the_header_is_refused() -> None:
    read = False

    async def reader() -> bytes:
        nonlocal read
        read = True
        return b"{}"

    with pytest.raises(AuthError):
        await svc.handle(wire.Endpoint.changes, "Bearer not-a-token", reader)
    assert read is False


# ---------------------------------------------------------------------------
# Filing and the conversation


async def test_a_report_from_a_source_becomes_a_task_with_the_reporter_as_declared() -> None:
    w, inst = await _world_and_installation()
    snap = await inst.file("Saving loses the last line", key="k1")
    assert snap.phase == "received"
    again = await inst.file("Saving loses the last line", key="k1")
    assert again.report_id == snap.report_id
    task = await w.task_of(snap.report_id)
    assert task.title == "Reported: Saving loses the last line"
    description = task.description or ""
    assert "`Elsewhere`" in description and "`Ada Lovelace`" in description
    assert "`ada`" in description and "as that installation declares them" in description
    async with w.operator() as s:
        view = await reports_svc.read_for_task(
            s, org_id=w.op_org, actor_id=w.op_user, task_id=task.id
        )
    assert (view.source_name, view.reporter_name, view.reporter_handle) == (
        "Elsewhere",
        "Ada Lovelace",
        "ada",
    )


async def test_a_declared_name_cannot_break_out_of_its_code_span() -> None:
    w, inst = await _world_and_installation()
    snap = await inst.call(
        wire.Endpoint.reports,
        {
            "idempotency_key": "x",
            "body": "text",
            "reporter": {"name": "`` [x](/admin) ``", "handle": "@user:abc"},
            "interface": "api",
        },
    )
    assert isinstance(snap, wire.ReportSnapshot)
    description = (await w.task_of(snap.report_id)).description or ""
    assert "``` `` [x](/admin) `` ```" in description
    from mycelium_core.services.reference_extract import extract_references

    assert extract_references(description) == []


async def test_the_question_the_answer_and_the_reporters_actions_travel_both_ways() -> None:
    w, inst = await _world_and_installation()
    snap = await inst.file()
    task = await w.task_of(snap.report_id)
    async with w.operator() as s:
        await reports_svc.answer(
            s,
            org_id=w.op_org,
            actor_id=w.op_user,
            task_id=task.id,
            body="Which browser?",
            asks_answer=True,
        )
    feed = await inst.changes()
    [seen] = feed.reports
    assert seen.phase == "awaiting_you"
    assert [(m.body, m.open_question) for m in seen.messages] == [("Which browser?", True)]
    # Nobody on this installation is the reporter, so nobody here is told.
    async with w.operator() as s:
        told = (
            await s.execute(
                select(func.count())
                .select_from(Notification)
                .where(Notification.kind == reports_svc.NOTIFY_KIND_TO_REPORTER)
            )
        ).scalar_one()
    assert told == 0
    after = await inst.write(snap.report_id, "Firefox 140")
    assert after.phase == "received"
    assert after.messages[0].open_question is False
    await inst.call(
        wire.Endpoint.seen,
        {"report_id": str(snap.report_id), "message_ids": [str(after.messages[0].id)]},
    )
    confirmed = await inst.write(snap.report_id, action="confirm")
    assert confirmed.confirmed_at is not None
    withdrawn = await inst.write(snap.report_id, action="withdraw")
    assert withdrawn.phase == "withdrawn"
    again = await inst.write(snap.report_id, action="withdraw")
    assert again.withdrawn_at == withdrawn.withdrawn_at


async def test_still_broken_from_a_source_puts_the_task_back() -> None:
    w, inst = await _world_and_installation()
    snap = await inst.file()
    task = await w.task_of(snap.report_id)
    async with w.operator() as s:
        await s.execute(
            text(
                "INSERT INTO workflow_transitions (org_id, workflow_id, from_state_id, to_state_id)"
                " SELECT :o, d.workflow_id, d.id, t.id FROM workflow_states d"
                " JOIN workflow_states t ON t.workflow_id = d.workflow_id AND t.name = 'todo'"
                " WHERE d.org_id = :o AND d.name = 'done'"
            ),
            {"o": w.op_org},
        )
    await w.move(task.id, "in_progress")
    await w.move(task.id, "done")
    assert (await inst.changes()).reports[0].phase == "resolved"
    back = await inst.write(snap.report_id, "Still fails", action="still_broken")
    assert back.phase == "received"
    assert (await w.task_of(snap.report_id)).state_id == await w.state("todo")


# ---------------------------------------------------------------------------
# The feed


async def test_the_feed_gives_each_changed_report_once_after_the_cursor() -> None:
    w, inst = await _world_and_installation()
    first = await inst.file("first")
    second = await inst.file("second")
    feed = await inst.changes()
    assert [r.report_id for r in feed.reports] == [first.report_id, second.report_id]
    assert (await inst.changes(feed.cursor)).reports == []
    # Three changes to the first report are one entry, as it is now.
    task = await w.task_of(first.report_id)
    async with w.operator() as s:
        await reports_svc.answer(
            s, org_id=w.op_org, actor_id=w.op_user, task_id=task.id, body="a", asks_answer=False
        )
    # Its own transaction, as each request is: the messages of one
    # transaction share their instant, and have no order between them.
    async with w.operator() as s:
        await reports_svc.answer(
            s, org_id=w.op_org, actor_id=w.op_user, task_id=task.id, body="b", asks_answer=False
        )
    await w.move(task.id, "in_progress")
    later = await inst.changes(feed.cursor)
    assert [r.report_id for r in later.reports] == [first.report_id]
    assert later.reports[0].phase == "in_progress"
    assert [m.body for m in later.reports[0].messages] == ["a", "b"]
    assert later.cursor > feed.cursor
    beyond = await inst.changes(later.cursor + 1000)
    assert (beyond.reports, beyond.cursor) == ([], later.cursor + 1000)


async def test_a_change_committed_late_is_not_behind_the_cursor() -> None:
    """Two changes in flight at once, the first written committing last, with
    the source reading in between: both reach it.

    Observed failing on 2026-12-21 with ``report_feed_touch`` taking its
    number where the change is written: the first change never arrived."""
    w, inst = await _world_and_installation()
    first = await inst.file("first")
    second = await inst.file("second")
    start = (await inst.changes()).cursor
    tasks = {r: (await w.task_of(r)).id for r in (first.report_id, second.report_id)}

    async def answer_second() -> None:
        async with w.operator() as s:
            await reports_svc.answer(
                s,
                org_id=w.op_org,
                actor_id=w.op_user,
                task_id=tasks[second.report_id],
                body="b",
                asks_answer=False,
            )

    async with w.operator() as s:
        await reports_svc.answer(
            s,
            org_id=w.op_org,
            actor_id=w.op_user,
            task_id=tasks[first.report_id],
            body="a",
            asks_answer=False,
        )
        other = asyncio.create_task(answer_second())
        # Time for the second to commit, if nothing holds it.
        await asyncio.wait({other}, timeout=5)
        between = await inst.changes(start)
    await other
    after = await inst.changes(between.cursor)
    got = {r.report_id for r in [*between.reports, *after.reports]}
    assert got == {first.report_id, second.report_id}


async def test_a_change_waits_for_the_number_of_the_one_before_it() -> None:
    """A transaction that has its number and has not committed holds the next
    of the same source, or a cursor could read past it. ``SET CONSTRAINTS``
    keeps open the instant between the two, which a commit closes at once.

    Observed failing on 2026-12-21 with the lock taken out of
    ``report_feed_number``: the second change committed first."""
    w, inst = await _world_and_installation()
    first = await inst.file("first")
    second = await inst.file("second")
    start = (await inst.changes()).cursor

    async def answer(report_id: uuid.UUID, numbered: asyncio.Event | None = None) -> None:
        task_id = (await w.task_of(report_id)).id
        async with w.operator() as s:
            await reports_svc.answer(
                s, org_id=w.op_org, actor_id=w.op_user, task_id=task_id,
                body="a", asks_answer=False,
            )  # fmt: skip
            if numbered is not None:
                await s.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
                numbered.set()
                await asyncio.sleep(1.5)

    numbered = asyncio.Event()
    slow = asyncio.create_task(answer(first.report_id, numbered))
    await numbered.wait()
    quick = asyncio.create_task(answer(second.report_id))
    await asyncio.wait({quick}, timeout=0.7)
    assert not quick.done()
    await asyncio.gather(slow, quick)
    got = [r.report_id for r in (await inst.changes(start)).reports]
    assert got == [first.report_id, second.report_id]


async def test_a_source_reads_and_writes_only_the_reports_it_filed() -> None:
    """Observed failing on 2026-12-21 with the source clause of
    ``p_user_reports_read`` widened to any report filed by any source while
    a source is set: the other source's feed returned the first source's
    report. Restored, it passes."""
    _w, inst = await _world_and_installation()
    other = await _paired("Another")
    theirs = await inst.file("theirs")
    assert (await other.changes()).reports == []
    with pytest.raises(NotFoundError):
        await other.write(theirs.report_id, "not mine")
    async with admin_session() as s:
        # A feed row naming another source's report yields nothing: the
        # snapshot is read under the source's own policy clause.
        await s.execute(
            text("UPDATE report_feed SET source_id = :o WHERE report_id = :r"),
            {"o": other.source_id, "r": theirs.report_id},
        )
    assert (await other.changes()).reports == []


# ---------------------------------------------------------------------------
# Limits, the closed schema, the destination


async def test_the_daily_limit_of_a_source_is_charged_in_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w, inst = await _world_and_installation()
    snap = await inst.file("a" * 40)
    async with w.operator() as s:
        one = (
            await s.execute(select(UserReport.stored_bytes).where(UserReport.id == snap.report_id))
        ).scalar_one()
    monkeypatch.setattr(get_settings(), "report_source_bytes_per_day", 2 * one - 10)
    with pytest.raises(QuotaExceededError) as exc:
        await inst.file("b" * 40)
    assert exc.value.code == MessageCode.REPORT_BYTES_EXCEEDED
    await inst.file("c" * 10)


@pytest.mark.parametrize(
    "extra",
    [
        {"priority": "urgent"},
        {"reporter": {"name": "A", "handle": "a", "user_id": "x"}},
        {"context": {"route": "/x", "assignee": "me"}},
    ],
)
async def test_an_unknown_key_at_any_level_is_refused(extra: dict[str, Any]) -> None:
    _w, inst = await _world_and_installation()
    with pytest.raises(UnprocessableError) as exc:
        await inst.file(**extra)
    assert exc.value.code == MessageCode.REPORT_INTAKE_BODY_INVALID


async def test_reports_off_here_are_refused_and_status_says_so() -> None:
    w, inst = await _world_and_installation()
    del w
    status = await inst.call(wire.Endpoint.status)
    assert isinstance(status, wire.StatusOut) and status.accepting is True
    async with admin_session() as s:
        await reports_svc.configure(
            s,
            report_mode=reports_svc.ReportMode.off,
            org_id=None,
            project_tag_id=None,
            user_id=None,
        )
    with pytest.raises(ForbiddenError):
        await inst.file()
    status = await inst.call(wire.Endpoint.status)
    assert isinstance(status, wire.StatusOut) and status.accepting is False


async def test_a_source_report_has_no_reporter_user() -> None:
    w, inst = await _world_and_installation()
    snap = await inst.file()
    async with w.operator() as s:
        row = (
            await s.execute(select(UserReport).where(UserReport.id == snap.report_id))
        ).scalar_one()
    assert (row.reporter_user_id, row.source_id) == (None, inst.source_id)
