"""The pull sync: a source's recordings become notes (docs/adr/0097).

A pull connector (``ingest_connectors.mode = 'pull'``) reads, through a source
adapter (``mycelium_core.sources``), from a remote MCP server its acting person
connected (docs/adr/0095). One run:

1. is CLAIMED in a committed transaction before any work (:func:`claim_due`):
   ``sync_claimed_until`` is a lease, renewed after every recording, so one run
   per connector exists across replicas, and a run that died is taken over
   when its lease ends;
2. lists the source from its cursor minus an overlap window (a listing is not
   a change feed) and adds the recordings still missing a section whose
   re-check window is open;
3. writes each recording in a transaction of its own, as the acting person,
   with the actor kind ``ingest_connector`` (the same identity a push delivery
   has), at most ``source_sync_max_items_per_run`` of them;
4. records the outcome, the counts, the new cursor and the next due time.

A recording is one ``voice`` note with one part per section: a header (source,
start, duration), the summary, the marked moments, the transcript. Each part
the sync wrote is remembered with the version it left; a later run rewrites a
part only while it is still at that version, so a person's edit to a part is
kept and the other parts still update (the part-level form of docs/adr/0086's
rule). A part a person removed is not brought back, nor a deleted note. The
audio is streamed from the source to the attachment store (docs/adr/0087) and
becomes the note's ``audio_ref``, once.

What a run does NOT do: it does not re-read a recording that started before
the overlap window and is not missing anything, so a summary the source
regenerates weeks later is not picked up; it does not
transcribe (Mycelium's own transcription stays a person's action on the note);
it does not delete a note when the recording disappears from the source.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import uuid
import zoneinfo
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import ConflictError, DomainError, NotFoundError, UnprocessableError
from mycelium_core.i18n import DEFAULT_LOCALE, MessageCode, render
from mycelium_core.models.ingest_connector import (
    IngestConnector,
    IngestConnectorMode,
    IngestItem,
    IngestKind,
    IngestOutcome,
    SyncInterval,
    SyncOutcome,
)
from mycelium_core.models.mcp_connection import McpConnection, McpConnectionStatus
from mycelium_core.models.membership import Membership, Role
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.organization import Organization
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.user import User
from mycelium_core.services import (
    attachments,
    mcp_connections,
    note_parts,
    notes,
    source_takeover,
    tag_assignment,
)
from mycelium_core.services import ingest_connectors as connectors
from mycelium_core.services.source_session import SourceNetwork, open_session
from mycelium_core.sources import (
    Recording,
    SourceAdapter,
    SourceError,
    SourceUnsupported,
    ToolSession,
    get_adapter,
)
from mycelium_core.sources.plaud import hms

_log = logging.getLogger("mycelium.source_sync")

#: Sections in the order their parts sit in the note.
SECTIONS = ("header", "summary", "marks", "transcript")
_PART_TITLES = {
    "summary": MessageCode.SOURCE_PART_SUMMARY,
    "marks": MessageCode.SOURCE_PART_MARKS,
    "transcript": MessageCode.SOURCE_PART_TRANSCRIPT,
}
#: The type of a recording from how many people speak in it (design note
#: 89986f80): applied only if the workspace has a generic tag of that name.
_TYPE_BY_SPEAKERS = ((1, "memo"), (2, "call"))
_TYPE_MANY = "meeting"


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


# --- claiming -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Claim:
    connector_id: uuid.UUID
    org_id: uuid.UUID
    acting_user_id: uuid.UUID
    started_at: datetime.datetime


async def _workspaces() -> list[tuple[uuid.UUID, uuid.UUID]]:
    """(org, a member to open its tenant session with). The member only sets
    the session's tenant: a claim touches ``ingest_connectors``, whose policy
    is the workspace alone."""
    async with admin_session() as s:
        orgs = (await s.execute(select(Organization.id).order_by(Organization.id))).scalars().all()
        out: list[tuple[uuid.UUID, uuid.UUID]] = []
        for org_id in orgs:
            member = (
                await s.execute(
                    select(Membership.user_id)
                    .where(Membership.org_id == org_id, Membership.role == Role.owner)
                    .order_by(Membership.created_at, Membership.user_id)
                    .limit(1)
                )
            ).scalar_one_or_none()
            if member is not None:
                out.append((org_id, member))
        return out


_CLAIM_SQL = text(
    """
    UPDATE ingest_connectors c
       SET sync_claimed_until = now() + make_interval(secs => :lease),
           sync_started_at = now(),
           sync_requested_at = NULL
     WHERE c.id IN (
           SELECT id FROM ingest_connectors
            WHERE org_id = :org
              AND mode = 'pull'
              AND revoked_at IS NULL
              AND (sync_claimed_until IS NULL OR sync_claimed_until < now())
              AND (sync_requested_at IS NOT NULL OR next_sync_at <= now())
            ORDER BY coalesce(sync_requested_at, next_sync_at)
            LIMIT :n
            FOR UPDATE SKIP LOCKED)
    RETURNING c.id, c.org_id, c.acting_user_id, c.sync_started_at
    """
)


async def claim_due(limit: int = 10) -> list[Claim]:
    """Claim the pull connectors that are due or asked for, across workspaces.
    Each workspace's claim commits before this returns, so the work that
    follows runs under a lease another replica sees."""
    lease = get_settings().source_sync_lease_seconds
    claims: list[Claim] = []
    for org_id, member in await _workspaces():
        if len(claims) >= limit:
            break
        async with tenant_session(str(org_id), str(member), actor_kind="system") as s:
            rows = (
                await s.execute(
                    _CLAIM_SQL, {"lease": lease, "org": org_id, "n": limit - len(claims)}
                )
            ).all()
        claims.extend(Claim(r[0], r[1], r[2], r[3]) for r in rows)
    return claims


async def _renew(claim: Claim) -> bool:
    """Extend the lease; False when this run no longer holds it."""
    lease = get_settings().source_sync_lease_seconds
    async with tenant_session(
        str(claim.org_id), str(claim.acting_user_id), actor_kind="system"
    ) as s:
        held = (
            await s.execute(
                text(
                    "UPDATE ingest_connectors SET sync_claimed_until = now() "
                    "+ make_interval(secs => :lease) "
                    "WHERE id = :id AND sync_started_at = :started RETURNING id"
                ),
                {"lease": lease, "id": claim.connector_id, "started": claim.started_at},
            )
        ).first()
    return held is not None


# --- one run ------------------------------------------------------------------


@dataclass(frozen=True)
class Position:
    """Where a connector is in its source (``ingest_connectors.sync_cursor``):
    the start of the latest recording a run read, and the recordings a run
    failed to read before they were ever written, each with the time until
    which it is tried again."""

    since: datetime.datetime | None = None
    retry: dict[str, datetime.datetime] = field(default_factory=dict)

    @classmethod
    def load(cls, raw: dict[str, Any] | None) -> Position:
        raw = raw or {}
        since = raw.get("since")
        return cls(
            since=datetime.datetime.fromisoformat(since) if since else None,
            retry={
                k: datetime.datetime.fromisoformat(v) for k, v in (raw.get("retry") or {}).items()
            },
        )

    def dump(self) -> dict[str, Any]:
        out: dict[str, Any] = {"since": self.since.isoformat() if self.since else None}
        if self.retry:
            out["retry"] = {k: v.isoformat() for k, v in sorted(self.retry.items())}
        return out


@dataclass
class RunReport:
    outcome: SyncOutcome
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    failed: int = 0
    error: str | None = None
    position: Position | None = None
    errors: list[str] = field(default_factory=list)
    #: A takeover (decision 9): delivered items bound this run, and, when the
    #: run listed the whole source, those it could not bind.
    takeover: source_takeover.Plan | None = None
    takeover_complete_listing: bool = False

    def counts(self) -> dict[str, int]:
        out = {
            "created": self.created,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "failed": self.failed,
        }
        if self.takeover is not None:
            out["adopted"] = len(self.takeover.bind)
            if self.takeover_complete_listing:
                out["not_adopted"] = len(self.takeover.unmatched) + len(self.takeover.ambiguous)
        return out


def _session_for(claim: Claim) -> Any:
    return tenant_session(
        str(claim.org_id),
        str(claim.acting_user_id),
        actor_kind="ingest_connector",
        actor_subject_id=str(claim.connector_id),
    )


_network_override: SourceNetwork | None = None


def set_network_override(network: SourceNetwork | None) -> None:
    """Test seam: the network every run uses when none is passed (the worker
    passes none). The address check stays the production one."""
    global _network_override
    _network_override = network


@dataclass(frozen=True, slots=True)
class OpenSource:
    adapter: SourceAdapter
    tools: ToolSession
    position: Position
    #: It takes over a push connector's deliveries (decision 9).
    takes_over: bool = False


@asynccontextmanager
async def open_source(
    claim: Claim, *, network: SourceNetwork | None = None
) -> AsyncIterator[OpenSource]:
    """The connector's adapter and an initialised session with its source,
    authenticated with the acting person's connection (docs/adr/0095)."""
    network = network or _network_override or SourceNetwork()
    async with _session_for(claim) as s:
        connector = await s.get(IngestConnector, claim.connector_id)
        if connector is None or connector.mode != IngestConnectorMode.pull.value:
            raise NotFoundError(MessageCode.INGEST_CONNECTOR_NOT_FOUND)
        adapter = get_adapter(connector.adapter or "")
        if adapter is None:
            raise SourceUnsupported(f"no adapter named {connector.adapter!r}")
        if connector.mcp_connection_id is None:
            raise SourceUnsupported("the connector's external source was removed")
        conn = (
            await s.execute(
                select(McpConnection).where(McpConnection.id == connector.mcp_connection_id)
            )
        ).scalar_one_or_none()
        if conn is None or conn.status is not McpConnectionStatus.active:
            raise SourceUnsupported("the external source is not connected")
        server_url, connection_id = conn.server_url, conn.id
        position = Position.load(connector.sync_cursor)
        takes_over = connector.takes_over_connector_id is not None
    async with network.client() as auth_http:
        token = await mcp_connections.access_token(
            auth_http,
            org_id=claim.org_id,
            owner_id=claim.acting_user_id,
            connection_id=connection_id,
        )
    async with open_session(server_url, token, network=network) as tools:
        adapter.check(tools)
        yield OpenSource(adapter=adapter, tools=tools, position=position, takes_over=takes_over)


async def run(claim: Claim, *, network: SourceNetwork | None = None) -> RunReport:
    """One sync of one claimed connector. Never raises for a source's fault:
    the outcome is recorded on the connector and returned."""
    report = RunReport(outcome=SyncOutcome.ok)
    try:
        async with open_source(claim, network=network) as src:
            await _sync(claim, src.adapter, src.tools, src.position, report, src.takes_over)
    except DomainError as exc:
        report.outcome = SyncOutcome.failed
        report.error = exc.code.value
    except SourceError as exc:
        report.outcome = SyncOutcome.failed
        report.error = str(exc)[:500]
    except Exception as exc:
        _log.exception("pull sync failed connector=%s", claim.connector_id)
        report.outcome = SyncOutcome.failed
        report.error = f"internal error ({type(exc).__name__})"
    await _finish(claim, report)
    return report


async def _sync(
    claim: Claim,
    adapter: SourceAdapter,
    tools: ToolSession,
    position: Position,
    report: RunReport,
    takes_over: bool = False,
) -> None:
    settings = get_settings()
    since = (
        position.since - datetime.timedelta(days=settings.source_sync_overlap_days)
        if position.since
        else None
    )
    refs = await adapter.list_since(tools, since)
    if takes_over:
        # Before anything is written: a recording the replaced connector
        # delivered must be known when the loop below reaches it, or it
        # becomes a second note. Every run binds, not only the first, so a
        # recording the zap delivers while both still run is bound too.
        async with _session_for(claim) as s:
            connector = await s.get(IngestConnector, claim.connector_id)
            if connector is not None:
                report.takeover = await source_takeover.bind_delivered(
                    s, connector=connector, adapter_name=adapter.name, refs=refs
                )
                report.takeover_complete_listing = since is None
        if report.takeover is not None and report.takeover_complete_listing:
            for delivered_ref in report.takeover.unmatched + report.takeover.ambiguous:
                _log.info(
                    "takeover connector=%s left %s unbound (%s)",
                    claim.connector_id,
                    delivered_ref,
                    "ambiguous" if delivered_ref in report.takeover.ambiguous else "no recording",
                )
    now = _now()
    async with _session_for(claim) as s:
        items = {
            i.external_ref: i
            for i in (
                await s.execute(
                    select(IngestItem).where(IngestItem.connector_id == claim.connector_id)
                )
            ).scalars()
        }
    # What to read, in priority order, oldest first within each: recordings
    # never written (the listing's new ones, and those a run failed to read,
    # for the re-check window); recordings missing a section; recordings
    # already whole inside the overlap, whose fingerprints make an unchanged
    # one a read and no write. The per-run limit cuts the last group first,
    # so a busy week of known recordings never starves a new one.
    retry = {k: v for k, v in position.retry.items() if v > now and k not in items}
    started = {r.source_id: r.started_at for r in refs}
    rank: dict[str, int] = {}
    for ref in refs:
        item = items.get(ref.source_id)
        rank[ref.source_id] = 0 if item is None else 1 if _wants_recheck(item, now) else 2
    for ref_id in retry:
        rank.setdefault(ref_id, 0)
    for ref_id, item in items.items():
        if ref_id not in rank and _wants_recheck(item, now):
            rank[ref_id] = 1
    far = datetime.datetime.max.replace(tzinfo=datetime.UTC)
    ordered = sorted(rank, key=lambda k: (rank[k], started.get(k, far), k))

    limit = settings.source_sync_max_items_per_run
    cursor = position.since
    window = datetime.timedelta(days=settings.source_sync_recheck_days)
    for n, source_id in enumerate(ordered):
        if n >= limit:
            break
        try:
            recording = await adapter.fetch(tools, source_id)
            async with _session_for(claim) as s:
                outcome = await apply_recording(
                    s, claim=claim, adapter=adapter, tools=tools, recording=recording
                )
            if outcome is IngestOutcome.created:
                report.created += 1
            elif outcome in (IngestOutcome.unchanged, IngestOutcome.erased):
                report.unchanged += 1
            else:
                report.updated += 1
            retry.pop(source_id, None)
        except Exception as exc:
            if not isinstance(exc, SourceError):
                _log.exception(
                    "pull sync item failed connector=%s item=%s", claim.connector_id, source_id
                )
            report.failed += 1
            report.errors.append(
                str(exc)[:200]
                if isinstance(exc, SourceError)
                else f"internal error ({type(exc).__name__})"
            )
            if source_id not in items:
                # Never written: no item remembers it, so the cursor moving
                # past it would lose it. It is read again until the window
                # ends, like a recording missing a section.
                retry.setdefault(source_id, now + window)
        # The cursor follows the listing, written or not: a recording that
        # failed is in ``retry``, not a reason to read a growing window.
        at = started.get(source_id)
        if at is not None and (cursor is None or at > cursor):
            cursor = at
        if not await _renew(claim):
            report.errors.append("the run lost its lease")
            break
    # Recordings beyond the limit are not lost: they are newer than the
    # cursor, or inside the overlap window, so the next run lists them again.
    report.position = Position(since=cursor, retry=retry)
    if report.failed:
        report.outcome = SyncOutcome.partial
        report.error = "; ".join(dict.fromkeys(report.errors))[:500]


def _wants_recheck(item: IngestItem, now: datetime.datetime) -> bool:
    state = item.pull_state or {}
    if not state.get("missing") or item.note_id is None:
        return False
    return item.recheck_until is not None and item.recheck_until > now


async def _finish(claim: Claim, report: RunReport) -> None:
    async with tenant_session(
        str(claim.org_id), str(claim.acting_user_id), actor_kind="system"
    ) as s:
        row = (
            await s.execute(
                select(IngestConnector)
                .where(IngestConnector.id == claim.connector_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None or row.sync_started_at != claim.started_at:
            return  # another run took the connector over: its record wins
        now = _now()
        row.last_sync_at = now
        row.last_sync_outcome = report.outcome.value
        row.last_sync_error = report.error
        row.last_sync_counts = report.counts()
        if report.position is not None:
            row.sync_cursor = report.position.dump()
        interval = SyncInterval(row.sync_interval or SyncInterval.manual.value)
        row.next_sync_at = connectors.next_sync_after(now, interval)
        row.sync_claimed_until = None
        row.sync_started_at = None
        await s.flush()


# --- one recording -> one note --------------------------------------------------


@dataclass(frozen=True)
class _Rendered:
    bodies: dict[str, str]
    title: str | None


async def _person_locale(session: AsyncSession, user_id: uuid.UUID) -> tuple[str, str | None]:
    row = (
        await session.execute(select(User.language, User.timezone).where(User.id == user_id))
    ).first()
    return ((row[0] if row else None) or DEFAULT_LOCALE, row[1] if row else None)


def _duration(ms: int) -> str:
    s = max(0, ms) // 1000
    return (
        f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"
    )


def render_sections(
    recording: Recording, *, source_label: str, language: str, timezone: str | None
) -> dict[str, str]:
    """The body of each section the recording has. A section the source does
    not have yet is absent, not empty."""
    try:
        tz = zoneinfo.ZoneInfo(timezone) if timezone else datetime.UTC
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        tz = datetime.UTC
    start = recording.started_at.astimezone(tz).strftime("%Y-%m-%d %H:%M")
    header = render(
        MessageCode.SOURCE_HEADER,
        language,
        source=source_label,
        start=start,
        duration=_duration(recording.duration_ms),
    )
    if recording.transcript is None:
        header += "\n\n" + render(MessageCode.SOURCE_NO_TRANSCRIPT_YET, language)
    bodies = {"header": header}
    if recording.summary_md:
        bodies["summary"] = recording.summary_md
    if recording.marks:
        bodies["marks"] = "\n".join(f"- [{hms(m.at_ms)}]" for m in recording.marks)
    if recording.transcript is not None:
        lines: list[str] = []
        if recording.outline:
            lines.append(f"**{render(MessageCode.SOURCE_OUTLINE, language)}**\n")
            lines.extend(f"- [{hms(t.start_ms)}] {t.title}" for t in recording.outline)
            lines.append("")
        for seg in recording.transcript:
            who = f" {seg.speaker}" if seg.speaker else ""
            lines.append(f"**[{hms(seg.start_ms)}]{who}:** {seg.text}\n")
        bodies["transcript"] = "\n".join(lines).strip()
    return bodies


async def fingerprints(
    session: AsyncSession, *, adapter: SourceAdapter, recording: Recording, user_id: uuid.UUID
) -> dict[str, str]:
    """What the sync would write for ``recording``, as fingerprints per
    section: a later run that reads the same thing writes nothing."""
    language, timezone = await _person_locale(session, user_id)
    bodies = render_sections(
        recording, source_label=adapter.label, language=language, timezone=timezone
    )
    return {k: _sha(v) for k, v in bodies.items()}


def _type_name(recording: Recording) -> str | None:
    if recording.transcript is None:
        return None
    n = len(recording.speakers)
    if n == 0:
        return None
    for count, name in _TYPE_BY_SPEAKERS:
        if n == count:
            return name
    return _TYPE_MANY


async def apply_recording(
    session: AsyncSession,
    *,
    claim: Claim,
    adapter: SourceAdapter,
    tools: ToolSession,
    recording: Recording,
) -> IngestOutcome:
    """Write one recording into its note: create it, or bring each section the
    sync still owns up to date. Idempotent: the same recording twice writes
    nothing the second time."""
    connector = await session.get(IngestConnector, claim.connector_id)
    if connector is None:
        raise NotFoundError(MessageCode.INGEST_CONNECTOR_NOT_FOUND)
    org_id, actor_id = connector.org_id, connector.acting_user_id
    language, timezone = await _person_locale(session, actor_id)
    bodies = render_sections(
        recording, source_label=adapter.label, language=language, timezone=timezone
    )
    fps = {k: _sha(v) for k, v in bodies.items()}

    await session.execute(
        pg_insert(IngestItem)
        .values(
            id=uuid.uuid4(),
            org_id=org_id,
            connector_id=connector.id,
            external_ref=recording.source_id,
            kind=IngestKind.note.value,
            payload_sha256=b"",
            last_outcome=IngestOutcome.created.value,
            response_snapshot={},
        )
        .on_conflict_do_nothing(index_elements=["connector_id", "external_ref"])
    )
    item = (
        await session.execute(
            select(IngestItem)
            .where(
                IngestItem.connector_id == connector.id,
                IngestItem.external_ref == recording.source_id,
            )
            .with_for_update()
        )
    ).scalar_one()
    if item.last_outcome == IngestOutcome.erased.value:
        # A tombstone (docs/adr/0106): the note was erased, and the row keeps
        # nothing of it, not even the fingerprints of what arrives now.
        return IngestOutcome.erased
    state: dict[str, Any] = dict(item.pull_state or {})

    if item.note_id is None and not state.get("deleted"):
        return await _create_note(
            session,
            connector=connector,
            item=item,
            adapter=adapter,
            tools=tools,
            recording=recording,
            bodies=bodies,
            fps=fps,
        )

    note = (
        (await session.execute(select(Note).where(Note.id == item.note_id))).scalar_one_or_none()
        if item.note_id
        else None
    )
    if note is None or note.deleted_at is not None:
        state["deleted"] = True
        state["missing"] = []
        return await _record(
            session,
            item=item,
            state=state,
            fps=fps,
            note=None,
            outcome=IngestOutcome.target_deleted,
            connector=connector,
        )

    changed = False
    kept = False
    parts: dict[str, Any] = dict(state.get("parts") or {})
    old_fps: dict[str, str] = dict(state.get("fps") or {})
    if state.pop("adopted", False) and not old_fps:
        # A note a replaced connector delivered (decision 9): what the source
        # has now is what that note already says, so it is the baseline and
        # no part is written over the delivered text.
        old_fps = dict(fps)
        changed = True
    for section in SECTIONS:
        body = bodies.get(section)
        if body is None or old_fps.get(section) == fps[section]:
            continue
        ref = parts.get(section)
        if ref is None:
            part = await note_parts.create_part(
                session,
                org_id=org_id,
                actor_id=actor_id,
                note_id=note.id,
                body=body,
                title=_title(section, language),
                ord=await _ord_for(session, note.id, section, parts),
            )
            parts[section] = {"id": str(part.id), "version": int(part.version)}
            changed = True
        else:
            current = (
                await session.execute(select(NotePart).where(NotePart.id == uuid.UUID(ref["id"])))
            ).scalar_one_or_none()
            if current is None or int(current.version) != int(ref["version"]):
                # Edited or removed by a person since the sync wrote it: theirs.
                kept = True
            else:
                version = await note_parts.update_part(
                    session,
                    org_id=org_id,
                    actor_id=actor_id,
                    part_id=current.id,
                    expected_version=int(current.version),
                    body=body,
                    channel="api",
                )
                parts[section] = {"id": ref["id"], "version": int(version)}
                changed = True
        old_fps[section] = fps[section]
    state["parts"] = parts
    state["fps"] = old_fps
    if await _ensure_audio(
        session, connector=connector, note=note, tools=tools, recording=recording, state=state
    ):
        changed = True
    if await _ensure_type(
        session, connector=connector, note=note, recording=recording, state=state
    ):
        changed = True
    state["missing"] = sorted(still_missing(recording, state))
    outcome = (
        IngestOutcome.kept_local_edits
        if kept
        else IngestOutcome.updated
        if changed
        else IngestOutcome.unchanged
    )
    return await _record(
        session,
        item=item,
        state=state,
        fps=old_fps,
        note=note,
        outcome=outcome,
        connector=connector,
    )


def _title(section: str, language: str) -> str | None:
    code = _PART_TITLES.get(section)
    return render(code, language) if code else None


async def _ord_for(
    session: AsyncSession, note_id: uuid.UUID, section: str, parts: dict[str, Any]
) -> int | None:
    """Right after the nearest earlier section the sync still has, so a
    transcript that arrives late lands after the summary; at the end when the
    sync has nothing before it."""
    before = SECTIONS[: SECTIONS.index(section)]
    best: int | None = None
    for name in before:
        ref = parts.get(name)
        if ref is None:
            continue
        ord_ = (
            await session.execute(select(NotePart.ord).where(NotePart.id == uuid.UUID(ref["id"])))
        ).scalar_one_or_none()
        if ord_ is not None and (best is None or ord_ > best):
            best = ord_
    return None if best is None else best + 1


async def _create_note(
    session: AsyncSession,
    *,
    connector: IngestConnector,
    item: IngestItem,
    adapter: SourceAdapter,
    tools: ToolSession,
    recording: Recording,
    bodies: dict[str, str],
    fps: dict[str, str],
) -> IngestOutcome:
    org_id, actor_id = connector.org_id, connector.acting_user_id
    language, _ = await _person_locale(session, actor_id)
    project = connector.default_project_tag_id
    note = await notes.create_note(
        session,
        org_id=org_id,
        actor_id=actor_id,
        kind=NoteKind.voice,
        title=recording.title,
        text=bodies["header"],
        project_id=project,
        audio_seconds=recording.duration_ms // 1000 or None,
        channel="api",
    )
    header = (
        await session.execute(
            select(NotePart).where(NotePart.note_id == note.id).order_by(NotePart.ord).limit(1)
        )
    ).scalar_one()
    parts: dict[str, Any] = {"header": {"id": str(header.id), "version": int(header.version)}}
    for section in SECTIONS[1:]:
        body = bodies.get(section)
        if body is None:
            continue
        part = await note_parts.create_part(
            session,
            org_id=org_id,
            actor_id=actor_id,
            note_id=note.id,
            body=body,
            title=_title(section, language),
        )
        parts[section] = {"id": str(part.id), "version": int(part.version)}
    for tag_id in await connectors.tags_for_new_item(
        session, connector=connector, placed=project is not None
    ):
        await tag_assignment.attach_generic(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="note",
            entity_id=note.id,
            tag_id=tag_id,
            on_create=True,
        )
    state: dict[str, Any] = {"parts": parts, "fps": dict(fps)}
    await _ensure_audio(
        session, connector=connector, note=note, tools=tools, recording=recording, state=state
    )
    await _ensure_type(session, connector=connector, note=note, recording=recording, state=state)
    missing = still_missing(recording, state)
    state["missing"] = sorted(missing)
    item.note_id = note.id
    if missing:
        item.recheck_until = _now() + datetime.timedelta(
            days=get_settings().source_sync_recheck_days
        )
    return await _record(
        session,
        item=item,
        state=state,
        fps=fps,
        note=note,
        outcome=IngestOutcome.created,
        connector=connector,
    )


def still_missing(recording: Recording, state: dict[str, Any]) -> set[str]:
    """What the note still lacks: what the source does not have yet, and the
    audio while it is not attached (the source may have it and the attach
    failed, or the store could not take a stream)."""
    missing = set(recording.missing) - {"audio"}
    if not state.get("audio_attachment_id"):
        missing.add("audio")
    return missing


async def _ensure_audio(
    session: AsyncSession,
    *,
    connector: IngestConnector,
    note: Note,
    tools: ToolSession,
    recording: Recording,
    state: dict[str, Any],
) -> bool:
    """Stream the recording's audio into the note once. False when there was
    nothing to do."""
    if state.get("audio_attachment_id") or recording.audio is None:
        return False
    stream = getattr(tools, "stream", None)
    if stream is None or attachments.streaming_store() is None:
        state["audio_error"] = "streaming_store_unavailable"
        return False
    audio = recording.audio
    name = f"{(recording.title or recording.source_id)[:150]}.{audio.extension}"
    await session.refresh(note)
    async with stream(audio.url) as chunks:
        att = await attachments.stream_attachment(
            session,
            org_id=connector.org_id,
            actor_id=connector.acting_user_id,
            note_id=note.id,
            filename=name,
            mime_type=audio.mime_type,
            chunks=chunks,
        )
    await notes.update_note(
        session,
        org_id=connector.org_id,
        actor_id=connector.acting_user_id,
        note_id=note.id,
        expected_version=int(note.version),
        audio_ref=f"attachment:{att.id}",
        channel="api",
    )
    state["audio_attachment_id"] = str(att.id)
    state.pop("audio_error", None)
    return True


async def _ensure_type(
    session: AsyncSession,
    *,
    connector: IngestConnector,
    note: Note,
    recording: Recording,
    state: dict[str, Any],
) -> bool:
    """Tag the note memo, call or meeting once a transcript says how many
    people speak, if the workspace has that generic tag. Never creates it.
    Nothing when the person turned it off for this connector, and nothing is
    recorded, so turning it back on tags what is read from then on."""
    if not connector.type_from_speakers or state.get("type_tag"):
        return False
    name = _type_name(recording)
    if name is None:
        return False
    tag_id = (
        await session.execute(
            select(Tag.id).where(
                Tag.org_id == connector.org_id, Tag.kind == TagKind.generic, Tag.name == name
            )
        )
    ).scalar_one_or_none()
    state["type_tag"] = name
    if tag_id is None:
        return False
    await tag_assignment.attach_generic(
        session,
        org_id=connector.org_id,
        actor_id=connector.acting_user_id,
        entity="note",
        entity_id=note.id,
        tag_id=tag_id,
    )
    return True


async def _record(
    session: AsyncSession,
    *,
    item: IngestItem,
    state: dict[str, Any],
    fps: dict[str, str],
    note: Note | None,
    outcome: IngestOutcome,
    connector: IngestConnector,
) -> IngestOutcome:
    if note is not None:
        await session.refresh(note)
    result = connectors.DeliveryResult(
        item_id=item.id,
        kind=IngestKind.note,
        external_ref=item.external_ref,
        target_id=note.id if note is not None else None,
        outcome=outcome,
        project_tag_id=connector.default_project_tag_id,
    )
    if outcome is not IngestOutcome.unchanged:
        item.payload_sha256 = hashlib.sha256(
            json.dumps(fps, sort_keys=True).encode("utf-8")
        ).digest()
        item.target_version = int(note.version) if note is not None else item.target_version
        item.last_outcome = outcome.value
        item.response_snapshot = result.snapshot()
        item.pull_state = state
        if not state.get("missing"):
            item.recheck_until = None
        item.version += 1
        await session.flush()
    return outcome


# --- the person's side: create, ask -------------------------------------------


@dataclass(frozen=True, slots=True)
class SyncState:
    """What "Sync now" answered: queued for the worker, or already running
    since ``since``."""

    running: bool
    since: datetime.datetime | None


async def request_sync(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, connector_id: uuid.UUID
) -> SyncState:
    row = await connectors.get_manageable(
        session, org_id=org_id, actor_id=actor_id, connector_id=connector_id
    )
    if row.mode != IngestConnectorMode.pull.value:
        raise UnprocessableError(MessageCode.INGEST_CONNECTOR_NOT_PULL)
    if row.revoked_at is not None:
        raise ConflictError(MessageCode.INGEST_CONNECTOR_REVOKED)
    now = _now()
    if row.sync_claimed_until is not None and row.sync_claimed_until > now:
        return SyncState(running=True, since=row.sync_started_at)
    if row.sync_requested_at is None:
        row.sync_requested_at = now
        await session.flush()
    return SyncState(running=False, since=row.sync_requested_at)


__all__ = [
    "SECTIONS",
    "Claim",
    "RunReport",
    "SyncState",
    "apply_recording",
    "claim_due",
    "fingerprints",
    "open_source",
    "render_sections",
    "request_sync",
    "run",
    "set_network_override",
    "still_missing",
]
