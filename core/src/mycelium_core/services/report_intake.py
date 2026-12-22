"""Another installation reports here (docs/adr/0130 decisions 14-17, 20, 21;
migration 0110; the wire contract is :mod:`mycelium_core.report_wire`).

The platform administrator creates a source and reads a one-time pairing
code; the other installation's administrator enters it there, and that
installation sends the public half of a key it generated
(:func:`pair`). From then on every call it makes is signed with that key and
handled by :func:`handle`, in three steps, so that a caller who should be
turned away costs one header read:

1. :func:`verify_header`, before the body is read: the token's signature
   against the source's key, its audience, lifetime, method and endpoint, and
   the source's state. A forged token, an unknown source and a malformed
   header all answer the same ``report_intake.token_invalid``; only a request
   whose signature verifies is told that its source is revoked or suspended,
   because only the key's holder can provoke either answer.
2. The route reads the body, within the endpoint's bound.
3. :func:`accept_and_run`: the body's hash against the token, the ``jti``
   spent, and the operation run as that source (``db.as_report_source``), so
   the datastore admits the reports it filed and nothing else.

A report from a source becomes a report like any other, in the destination
the platform settings name (:func:`user_reports.file_into_destination`), with
the source instead of a reporter user and the reporter as the source declared
them. What the operators write back reaches the source through its feed
(:func:`_changes`): it reads, after its cursor, each report that changed, as
the report's reporter would read it.

What this does not protect against: a source's private key stolen from its
installation files and reads as that source until the administrator here
suspends or revokes it; a paired installation can declare any reporter, and
is shown as declaring them; the limits bound what one source costs, not what
many sources together do.
"""

from __future__ import annotations

import datetime as dt
import hmac
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core import report_wire as wire
from mycelium_core.db import admin_session, as_report_source
from mycelium_core.errors import (
    AuthError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    UnprocessableError,
)
from mycelium_core.i18n import MessageCode, render
from mycelium_core.keyed_secret import candidate_digests, digest
from mycelium_core.models.report_source import (
    ReportFeedEntry,
    ReportSource,
    ReportSourceToken,
    SourceStatus,
)
from mycelium_core.models.user_report import (
    MessageDirection,
    UserReport,
    UserReportMessage,
)
from mycelium_core.services import auth_throttle
from mycelium_core.services import user_reports as reports_svc

#: The actor kind of every write a source makes: the same as a report filed
#: here, so the audit reads "a report wrote this" either way.
ACTOR_KIND = "user_report"
_PAIRING_DOMAIN = b"report-pairing\x00"


# ---------------------------------------------------------------------------
# The platform administrator's side


class ReportSourceView(BaseModel):
    id: uuid.UUID
    name: str
    status: SourceStatus
    suspended: bool
    key_fingerprint: str | None
    client_info: dict[str, str]
    pairing_pending: bool
    pairing_expires_at: dt.datetime | None
    paired_at: dt.datetime | None
    last_seen_at: dt.datetime | None
    created_at: dt.datetime


class ReportPairingCode(BaseModel):
    """Shown once, to the administrator who asked for it: only its keyed
    digest is stored."""

    source_id: uuid.UUID
    code: str
    expires_at: dt.datetime


def _source_view(s: ReportSource) -> ReportSourceView:
    now = dt.datetime.now(dt.UTC)
    pending = (
        s.pairing_code_digest is not None
        and s.pairing_expires_at is not None
        and s.pairing_expires_at > now
    )
    return ReportSourceView(
        id=s.id,
        name=s.name,
        status=SourceStatus(s.status),
        suspended=s.suspended_at is not None,
        key_fingerprint=s.key_fingerprint,
        client_info={str(k): str(v) for k, v in (s.client_info or {}).items()},
        pairing_pending=pending,
        pairing_expires_at=s.pairing_expires_at if pending else None,
        paired_at=s.paired_at,
        last_seen_at=s.last_seen_at,
        created_at=s.created_at,
    )


async def _source(
    session: AsyncSession, source_id: uuid.UUID, *, lock: bool = False
) -> ReportSource:
    stmt = select(ReportSource).where(ReportSource.id == source_id)
    if lock:
        stmt = stmt.with_for_update()
    source = (await session.execute(stmt)).scalar_one_or_none()
    if source is None:
        raise NotFoundError(MessageCode.REPORT_SOURCE_NOT_FOUND)
    return source


async def list_sources(session: AsyncSession) -> list[ReportSourceView]:
    rows = (
        (await session.execute(select(ReportSource).order_by(ReportSource.name, ReportSource.id)))
        .scalars()
        .all()
    )
    return [_source_view(s) for s in rows]


async def create_source(
    session: AsyncSession, *, name: str, actor_id: uuid.UUID | None
) -> ReportSourceView:
    """``actor_id`` is the administrator who registered it, kept for the
    record; None when no person did, as in a fixture."""
    clean = reports_svc.clean(name).strip()[:120]
    if not clean:
        raise UnprocessableError(MessageCode.REPORT_SOURCE_NAME_INVALID)
    source = ReportSource(
        id=uuid.uuid4(),
        name=clean,
        status=SourceStatus.pending.value,
        created_by_user_id=actor_id,
    )
    session.add(source)
    await session.flush()
    await session.refresh(source)
    return _source_view(source)


async def issue_pairing_code(session: AsyncSession, *, source_id: uuid.UUID) -> ReportPairingCode:
    """A new one-time code for the source, replacing any outstanding one. On
    a paired source, pairing again replaces its key: that is how a key is
    rotated, and how a revoked source is brought back."""
    source = await _source(session, source_id, lock=True)
    code = wire.new_pairing_code()
    expires = dt.datetime.now(dt.UTC) + wire.PAIRING_CODE_TTL
    source.pairing_code_digest = digest(code, domain=_PAIRING_DOMAIN)
    source.pairing_expires_at = expires
    await session.flush()
    return ReportPairingCode(source_id=source.id, code=code, expires_at=expires)


async def set_suspended(
    session: AsyncSession, *, source_id: uuid.UUID, suspended: bool
) -> ReportSourceView:
    """Suspend or resume a source. While suspended every request it signs is
    refused right after its signature, before its body is read; resuming
    restores it as it was, with its key."""
    source = await _source(session, source_id, lock=True)
    if suspended and source.suspended_at is None:
        source.suspended_at = dt.datetime.now(dt.UTC)
    elif not suspended:
        source.suspended_at = None
    await session.flush()
    return _source_view(source)


async def revoke(session: AsyncSession, *, source_id: uuid.UUID) -> ReportSourceView:
    """Refuse the source from now on. The key is kept, so a request it signs
    is told it is revoked and stops, rather than being told it is invalid."""
    source = await _source(session, source_id, lock=True)
    source.status = SourceStatus.revoked.value
    source.revoked_at = dt.datetime.now(dt.UTC)
    source.pairing_code_digest = None
    source.pairing_expires_at = None
    await session.flush()
    return _source_view(source)


# ---------------------------------------------------------------------------
# Pairing


def _pairing_invalid() -> AuthError:
    return AuthError(MessageCode.REPORT_INTAKE_PAIRING_INVALID)


async def pair(body: bytes) -> wire.PairOut:
    """Another installation presents a pairing code and its public key.

    A wrong code is counted against one budget across every origin; past it
    every pending code is voided, so a code meets a bounded number of
    guesses an hour. The answer is the same either way, so a guesser cannot
    tell it burned the codes it was guessing. Opens its own sessions: the
    count commits on its own, outside the request's transaction."""
    data = _parse(wire.PairIn, body)
    try:
        raw_key = wire.decode_public_key(data.public_key)
    except wire.WireError as exc:
        raise UnprocessableError(MessageCode.REPORT_INTAKE_KEY_INVALID) from exc
    code = wire.normalize_pairing_code(data.pairing_code)
    paired: wire.PairOut | None = None
    if len(code) == wire.PAIRING_CODE_LENGTH:
        async with admin_session(actor_kind=ACTOR_KIND) as session:
            paired = await _pair_with(session, code, raw_key, data.client)
    if paired is not None:
        return paired
    if await auth_throttle.charge_pairing_failure():
        async with admin_session(actor_kind=ACTOR_KIND) as session:
            await session.execute(
                update(ReportSource)
                .where(ReportSource.pairing_code_digest.is_not(None))
                .values(pairing_code_digest=None, pairing_expires_at=None)
            )
    raise _pairing_invalid()


async def _pair_with(
    session: AsyncSession, code: str, raw_key: bytes, client: wire.ClientInfo
) -> wire.PairOut | None:
    # The lookup compares keyed digests of the code, never the code: what the
    # timing of an index lookup could reveal is a prefix of a keyed hash of
    # the caller's own guess, which says nothing of any real code.
    digests = [d for d, _ in candidate_digests(code, domain=_PAIRING_DOMAIN)]
    source = (
        await session.execute(
            select(ReportSource)
            .where(
                ReportSource.pairing_code_digest.in_(digests),
                ReportSource.pairing_expires_at > dt.datetime.now(dt.UTC),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if source is None:
        return None
    now = dt.datetime.now(dt.UTC)
    source.public_key = raw_key
    source.key_fingerprint = wire.fingerprint(raw_key)
    source.status = SourceStatus.active.value
    source.paired_at = now
    source.revoked_at = None
    source.pairing_code_digest = None
    source.pairing_expires_at = None
    source.client_info = {
        k: reports_svc.clean(v)[:200] for k, v in client.model_dump().items() if isinstance(v, str)
    }
    await session.flush()
    return wire.PairOut(
        source_id=source.id,
        source_name=source.name,
        key_fingerprint=source.key_fingerprint,
        accepts=list(wire.ACCEPTS),
    )


# ---------------------------------------------------------------------------
# Signed calls


@dataclass(frozen=True, slots=True)
class Verified:
    source_id: uuid.UUID
    public_key: bytes
    claims: wire.Claims


def _invalid() -> AuthError:
    return AuthError(MessageCode.REPORT_INTAKE_TOKEN_INVALID)


async def verify_header(endpoint: wire.Endpoint, authorization: str | None) -> Verified:
    """The source whose key signed this request's header, before its body is
    read. Writes nothing."""
    try:
        token = wire.bearer(authorization)
        source_id = wire.claimed_issuer(token)
    except wire.WireError as exc:
        raise _invalid() from exc
    async with admin_session(actor_kind=ACTOR_KIND) as session:
        source = (
            await session.execute(select(ReportSource).where(ReportSource.id == source_id))
        ).scalar_one_or_none()
    if source is None or source.public_key is None:
        raise _invalid()
    key = source.public_key
    try:
        claims = wire.verify(token, key, endpoint=endpoint)
    except wire.WireError as exc:
        raise _invalid() from exc
    _admitted(source, key)
    return Verified(source_id=source.id, public_key=key, claims=claims)


def _admitted(source: ReportSource, public_key: bytes) -> None:
    """Refuse a source that may not call now, or that has another key than the
    one that signed."""
    if source.status == SourceStatus.revoked.value:
        raise AuthError(MessageCode.REPORT_INTAKE_SOURCE_REVOKED)
    if source.status != SourceStatus.active.value or source.public_key != public_key:
        raise _invalid()
    if source.suspended_at is not None:
        raise ForbiddenError(MessageCode.REPORT_INTAKE_SOURCE_SUSPENDED)


async def _spend(session: AsyncSession, verified: Verified) -> None:
    """Admit the call and record its token, holding the source's row to the
    end of the transaction.

    Everything the header was accepted on is read again here. The caller
    decides how long its body takes, and in that time the source may have been
    suspended, revoked or paired again, and the token may have expired: a body
    held back past its token's end was accepted once for every request that
    held it, because the ``jti`` had been swept meanwhile.

    One clock, the database's, says what has expired, and only this source's
    rows are swept, under its lock: a sweep on another clock, or for a source
    whose calls are not waiting on this one, could drop a ``jti`` that this
    call still counts as live."""
    source = (
        await session.execute(
            select(ReportSource)
            .where(ReportSource.id == verified.source_id)
            # Not FOR UPDATE: whoever writes on one of the source's reports
            # holds its row by foreign key until they commit, and the source
            # would wait for them. A suspension or a new pairing still waits.
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if source is None:
        raise _invalid()
    _admitted(source, verified.public_key)
    now = (await session.execute(select(func.clock_timestamp()))).scalar_one()
    if verified.claims.expires_at <= now:
        raise _invalid()
    source.last_seen_at = now
    await session.execute(
        delete(ReportSourceToken).where(
            ReportSourceToken.source_id == source.id, ReportSourceToken.expires_at <= now
        )
    )
    try:
        async with session.begin_nested():
            session.add(
                ReportSourceToken(
                    source_id=verified.source_id,
                    jti=verified.claims.jti,
                    expires_at=verified.claims.expires_at,
                )
            )
            await session.flush()
    except IntegrityError as exc:
        raise _invalid() from exc


_Op = Callable[[AsyncSession, uuid.UUID, bytes], Awaitable[BaseModel]]


async def accept_and_run(verified: Verified, endpoint: wire.Endpoint, body: bytes) -> BaseModel:
    """Bind the token to the body actually received, spend it, and run the
    endpoint's operation as the source."""
    if not _same(verified.claims.body_hash, wire.body_hash(body)):
        raise _invalid()
    async with admin_session(actor_kind=ACTOR_KIND) as session:
        await _spend(session, verified)
        async with as_report_source(session, verified.source_id):
            return await _OPERATIONS[endpoint](session, verified.source_id, body)


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


async def handle(
    endpoint: wire.Endpoint,
    authorization: str | None,
    read_body: Callable[[], Awaitable[bytes]],
) -> BaseModel:
    """One signed call, in the order that costs a refused caller least."""
    verified = await verify_header(endpoint, authorization)
    body = await read_body()
    return await accept_and_run(verified, endpoint, body)


def _parse[M: BaseModel](model: type[M], body: bytes) -> M:
    try:
        data: Any = json.loads(body.decode("utf-8")) if body else {}
        return model.model_validate(data)
    except wire.UNREADABLE as exc:
        raise UnprocessableError(MessageCode.REPORT_INTAKE_BODY_INVALID) from exc


# ---------------------------------------------------------------------------
# What a source does


async def _snapshot(session: AsyncSession, report: UserReport) -> wire.ReportSnapshot:
    view = await reports_svc.reporter_view(session, report)
    return wire.ReportSnapshot(
        report_id=report.id,
        phase=view.phase.value,
        withdrawn_at=view.withdrawn_at,
        confirmed_at=view.confirmed_at,
        messages=[
            wire.SnapshotMessage(
                id=m.id,
                body=m.body,
                asks_answer=m.asks_answer,
                open_question=m.open_question,
                author_handle=m.author_handle,
                created_at=m.created_at,
            )
            for m in view.messages
            if m.direction is MessageDirection.to_reporter
        ],
    )


async def _report_of(
    session: AsyncSession, source_id: uuid.UUID, report_id: uuid.UUID
) -> UserReport:
    report = (
        await session.execute(
            select(UserReport).where(UserReport.id == report_id, UserReport.source_id == source_id)
        )
    ).scalar_one_or_none()
    if report is None:
        raise NotFoundError(MessageCode.REPORT_NOT_FOUND)
    return report


def _declared(value: str, limit: int) -> str:
    """A name the source declares, on one line."""
    return " ".join(reports_svc.clean(value).split())[:limit] or "?"


async def _file(session: AsyncSession, source_id: uuid.UUID, body: bytes) -> BaseModel:
    data = _parse(wire.ReportIn, body)
    text_ = reports_svc.clean(data.body)
    if not text_:
        raise UnprocessableError(MessageCode.REPORT_INTAKE_BODY_INVALID)
    await reports_svc.one_at_a_time(session, source_id=source_id)
    earlier = (
        await session.execute(
            select(UserReport).where(
                UserReport.source_id == source_id,
                UserReport.idempotency_key == data.idempotency_key,
            )
        )
    ).scalar_one_or_none()
    if earlier is not None:
        if earlier.body != text_:
            raise UnprocessableError(MessageCode.IDEMPOTENCY_BODY_MISMATCH)
        return await _snapshot(session, earlier)
    dest = await reports_svc.destination(session)
    name = _declared(data.reporter.name, 200)
    handle = _declared(data.reporter.handle, 120)
    context = {
        k: reports_svc.clean(v) for k, v in data.context.model_dump(exclude_none=True).items()
    }
    size = reports_svc.stored_size(text_, name, handle, data.idempotency_key, context)
    await reports_svc.charge(session, source_id=source_id, size=size)
    source = await _source(session, source_id)

    def describe(language: str, date: str) -> str:
        return render(
            MessageCode.REPORT_TASK_DESCRIPTION_SOURCE,
            language,
            source=reports_svc.inline(source.name),
            name=reports_svc.inline(name),
            handle=reports_svc.inline(handle),
            interface=data.interface.value,
            date=date,
            quoted=reports_svc.quoted(text_),
        )

    report = await reports_svc.file_into_destination(
        session,
        dest,
        UserReport(
            id=uuid.uuid4(),
            source_id=source_id,
            reporter_name=name,
            reporter_handle=handle,
            interface=data.interface.value,
            body=text_,
            context=context,
            stored_bytes=size,
            idempotency_key=data.idempotency_key,
        ),
        describe=describe,
    )
    return await _snapshot(session, report)


async def _message(session: AsyncSession, source_id: uuid.UUID, body: bytes) -> BaseModel:
    """What a source's reporter wrote. A repeated ``idempotency_key`` is a
    retry of the same message: it writes nothing and answers the report as it
    is now, whatever became of it since."""
    data = _parse(wire.MessageIn, body)
    await reports_svc.one_at_a_time(session, source_id=source_id)
    report = await _report_of(session, source_id, data.report_id)
    earlier = (
        await session.execute(
            select(UserReportMessage).where(
                UserReportMessage.report_id == report.id,
                UserReportMessage.idempotency_key == data.idempotency_key,
            )
        )
    ).scalar_one_or_none()
    if earlier is not None:
        same = earlier.body == reports_svc.clean(data.body) and earlier.action == data.action
        if not same:
            raise UnprocessableError(MessageCode.IDEMPOTENCY_BODY_MISMATCH)
        return await _snapshot(session, report)

    async def charge_source(size: int) -> None:
        await reports_svc.charge(session, source_id=source_id, size=size)

    await reports_svc.write_from_reporter(
        session,
        report,
        body=data.body,
        action=data.action,
        author_user_id=None,
        author_handle=_declared(data.author.handle, 120),
        by_agent=None,
        charge_bytes=charge_source,
        idempotency_key=data.idempotency_key,
    )
    return await _snapshot(session, report)


class _Empty(BaseModel):
    pass


async def _seen(session: AsyncSession, source_id: uuid.UUID, body: bytes) -> BaseModel:
    """The source says its reporter read these messages: the instant is kept
    once, the first time it is said."""
    data = _parse(wire.SeenIn, body)
    report = await _report_of(session, source_id, data.report_id)
    await session.execute(
        update(UserReportMessage)
        .where(
            UserReportMessage.report_id == report.id,
            UserReportMessage.id.in_(data.message_ids),
            UserReportMessage.direction == MessageDirection.to_reporter.value,
            UserReportMessage.seen_at.is_(None),
        )
        .values(seen_at=dt.datetime.now(dt.UTC))
    )
    return _Empty()


async def _changes(session: AsyncSession, source_id: uuid.UUID, body: bytes) -> BaseModel:
    """The reports of this source that changed after ``after``, each as it is
    now, oldest change first. The cursor to send next is the last one read."""
    data = _parse(wire.ChangesIn, body)
    rows = (
        await session.execute(
            select(ReportFeedEntry.report_id, ReportFeedEntry.seq)
            .where(ReportFeedEntry.source_id == source_id, ReportFeedEntry.seq > data.after)
            .order_by(ReportFeedEntry.seq)
            .limit(data.limit + 1)
        )
    ).all()
    more = len(rows) > data.limit
    rows = rows[: data.limit]
    snapshots = []
    for report_id, _seq in rows:
        report = (
            await session.execute(select(UserReport).where(UserReport.id == report_id))
        ).scalar_one_or_none()
        # Read under the source's own policy clause: a feed row naming a
        # report it did not file yields nothing.
        if report is not None:
            snapshots.append(await _snapshot(session, report))
    cursor = rows[-1][1] if rows else data.after
    return wire.ChangesOut(cursor=cursor, more=more, reports=snapshots)


async def _status(session: AsyncSession, source_id: uuid.UUID, body: bytes) -> BaseModel:
    if body:
        raise UnprocessableError(MessageCode.REPORT_INTAKE_BODY_INVALID)
    source = await _source(session, source_id)
    try:
        await reports_svc.destination(session)
        accepting = True
    except (ForbiddenError, ConflictError):
        accepting = False
    return wire.StatusOut(
        source_id=source.id,
        source_name=source.name,
        accepting=accepting,
        accepts=list(wire.ACCEPTS),
    )


_OPERATIONS: dict[wire.Endpoint, _Op] = {
    wire.Endpoint.reports: _file,
    wire.Endpoint.messages: _message,
    wire.Endpoint.seen: _seen,
    wire.Endpoint.changes: _changes,
    wire.Endpoint.status: _status,
}

#: Each signed endpoint's body bound, read before the body is.
BODY_MAX: dict[wire.Endpoint, int] = {
    wire.Endpoint.pair: wire.SMALL_BODY_MAX,
    wire.Endpoint.reports: wire.REPORT_BODY_MAX,
    wire.Endpoint.messages: wire.SMALL_BODY_MAX,
    wire.Endpoint.seen: wire.SMALL_BODY_MAX,
    wire.Endpoint.changes: wire.SMALL_BODY_MAX,
    wire.Endpoint.status: 0,
}

__all__ = [
    "ACTOR_KIND",
    "BODY_MAX",
    "ReportPairingCode",
    "ReportSourceView",
    "Verified",
    "accept_and_run",
    "create_source",
    "handle",
    "issue_pairing_code",
    "list_sources",
    "pair",
    "revoke",
    "set_suspended",
    "verify_header",
]
