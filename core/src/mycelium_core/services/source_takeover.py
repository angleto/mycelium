"""A pull connector takes over a push connector's deliveries (docs/adr/0097,
decision 9).

Before a pull connector reads a source, the same recordings may have been
arriving through a push connector, typically a zap. Without a takeover the
first sync, which lists the whole source, would write every one of them as a
second note. With one, each run binds, BEFORE it writes anything, every item
the push connector delivered to the recording it was, and the run then finds
those recordings known.

A zap delivered each recording with ``external_ref = "<adapter>:<create_time>"``
(``plaud:1733390400`` or ``plaud:2026-12-04T09:30:00Z``): the source's own id
was not in the zap's payload, its start time was. That time is not always the
instant it claims to be. Measured on production (2026-12-05): a zap wrote the
person's LOCAL wall clock with a ``Z``, ``plaud:2026-12-04T13:11:57Z`` for a
recording Plaud lists at ``12:11:57Z`` in Europe/Rome, and none of seven
deliveries matched. So a time written in UTC or with no offset is read two
ways, as the instant it claims and as wall-clock time in the acting person's
timezone (both readings of a wall time the clock passes twice), and a time
with an explicit non-zero offset, or epoch seconds, only as the instant it
is. A fixed offset would not do: the person's offset changes with daylight
saving time, and a zap writes the wall clock of the day the recording was
made.

A delivered item is bound to the ONE listed recording that started within
:data:`TOLERANCE` of any of its readings. One that matches none (the recording
is gone from the source, or outside this run's listing) or two (two
recordings a second apart, or one per reading) is not bound: guessing would
attach a recording to someone else's note.

A bound item carries the existing note and no fingerprints. The sync reads the
recording as missing its audio (a zap never carried it), and the first time it
reads it, it takes what the source has as the baseline: it writes no part over
the delivered text, adds the audio and the type tag, and from then on adds a
section the source changes as a part, like for any recording.

An item whose note was erased (``erased``, docs/adr/0106) is bound too, to a
tombstone of the pull connector: the recording is known, and the sync writes
nothing from it. Without it, the erased note would come back as a new one the
first time the pull connector listed its recording.
"""

from __future__ import annotations

import datetime
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.models.ingest_connector import (
    IngestConnector,
    IngestItem,
    IngestKind,
    IngestOutcome,
)
from mycelium_core.models.note import Note
from mycelium_core.models.user import User
from mycelium_core.sources import RecordingRef
from mycelium_core.timewindow import resolve_tz

#: How far a delivered start time may be from the source's. The zap passed
#: the source's own timestamp through, so they agree to the second; the
#: tolerance absorbs a rounding to seconds, not a different clock.
TOLERANCE = datetime.timedelta(seconds=2)


def parse_start(raw: str) -> datetime.datetime | None:
    """A delivered ``create_time``: epoch seconds or milliseconds, or ISO
    8601. None when it is neither."""
    raw = raw.strip()
    try:
        if raw.isdigit():
            n = int(raw)
            return datetime.datetime.fromtimestamp(n / 1000 if n > 10**11 else n, tz=datetime.UTC)
        ts = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, OverflowError, OSError):
        return None
    return (ts if ts.tzinfo else ts.replace(tzinfo=datetime.UTC)).astimezone(datetime.UTC)


def readings(raw: str, tz: datetime.tzinfo) -> list[datetime.datetime]:
    """Every instant a delivered ``create_time`` may mean, in UTC: the one it
    claims, and, when it is written in UTC or with no offset, the same wall
    clock in ``tz`` (both folds of an hour the clock passes twice). Empty
    when it is not a time."""
    instant = parse_start(raw)
    if instant is None:
        return []
    out = [instant]
    raw = raw.strip()
    if raw.isdigit() or tz is datetime.UTC:
        return out
    ts = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if ts.tzinfo is not None and ts.utcoffset() != datetime.timedelta(0):
        return out  # an explicit offset is taken at its word
    wall = ts.replace(tzinfo=None)
    for fold in (0, 1):
        at = wall.replace(tzinfo=tz, fold=fold).astimezone(datetime.UTC)
        if at not in out:
            out.append(at)
    return out


@dataclass(frozen=True, slots=True)
class Binding:
    external_ref: str
    source_id: str
    #: None for an erased delivery: the recording is bound to a tombstone.
    note_id: uuid.UUID | None


@dataclass
class Plan:
    """What a takeover binds from one listing, and what it leaves."""

    bind: list[Binding] = field(default_factory=list)
    #: Delivered items whose note or recording the pull connector already has.
    already: list[str] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)
    ambiguous: list[str] = field(default_factory=list)


def plan(
    delivered: Sequence[tuple[str, uuid.UUID | None]],
    refs: Sequence[RecordingRef],
    *,
    prefix: str,
    known_source_ids: set[str],
    bound_notes: set[uuid.UUID],
    tz: datetime.tzinfo = datetime.UTC,
) -> Plan:
    """Match each delivered ``(external_ref, note_id)`` to a listed recording,
    reading its time as :func:`readings` does in the person's ``tz``. Pure:
    the caller reads the rows and writes the bindings."""
    out = Plan()
    taken: set[str] = set(known_source_ids)
    for external_ref, note_id in delivered:
        if note_id is not None and note_id in bound_notes:
            out.already.append(external_ref)
            continue
        times = readings(external_ref[len(prefix) :], tz)
        hits = list(
            {
                r.source_id: r
                for r in refs
                if any(abs(r.started_at - at) <= TOLERANCE for at in times)
            }.values()
        )
        if not hits:
            out.unmatched.append(external_ref)
            continue
        if len(hits) > 1:
            out.ambiguous.append(external_ref)
            continue
        ref = hits[0]
        if ref.source_id in taken:
            out.already.append(external_ref)
            continue
        out.bind.append(Binding(external_ref, ref.source_id, note_id))
        taken.add(ref.source_id)
    return out


async def bind_delivered(
    session: AsyncSession,
    *,
    connector: IngestConnector,
    adapter_name: str,
    refs: Sequence[RecordingRef],
) -> Plan:
    """Bind, in ``session``, what ``connector.takes_over_connector_id``
    delivered of this adapter's source to the listed recordings. Idempotent:
    a delivered note or a recording the pull connector already has is left
    alone, so a second run binds nothing new."""
    replaced = connector.takes_over_connector_id
    if replaced is None:
        return Plan()
    prefix = f"{adapter_name}:"
    delivered = [
        (ref, note_id)
        for ref, note_id in (
            await session.execute(
                select(IngestItem.external_ref, IngestItem.note_id)
                .where(
                    IngestItem.connector_id == replaced,
                    IngestItem.external_ref.startswith(prefix),
                    or_(
                        IngestItem.note_id.is_not(None),
                        IngestItem.last_outcome == IngestOutcome.erased.value,
                    ),
                )
                .order_by(IngestItem.external_ref)
            )
        ).tuples()
    ]
    if not delivered:
        return Plan()
    mine = (
        await session.execute(
            select(IngestItem.external_ref, IngestItem.note_id).where(
                IngestItem.connector_id == connector.id
            )
        )
    ).tuples()
    known: set[str] = set()
    bound_notes: set[uuid.UUID] = set()
    for ref, note_id in mine:
        known.add(ref)
        if note_id is not None:
            bound_notes.add(note_id)
    # The zap wrote the wall clock of the person it delivered as, who is the
    # pull connector's acting person too (create_pull checks they are one).
    tz = resolve_tz(
        await session.scalar(select(User.timezone).where(User.id == connector.acting_user_id))
    )
    out = plan(
        delivered, refs, prefix=prefix, known_source_ids=known, bound_notes=bound_notes, tz=tz
    )
    recheck_until = datetime.datetime.now(datetime.UTC) + datetime.timedelta(
        days=get_settings().source_sync_recheck_days
    )
    for b in out.bind:
        if b.note_id is None:
            session.add(
                IngestItem(
                    org_id=connector.org_id,
                    connector_id=connector.id,
                    external_ref=b.source_id,
                    kind=IngestKind.note.value,
                    payload_sha256=b"",
                    last_outcome=IngestOutcome.erased.value,
                    response_snapshot={},
                )
            )
            continue
        session.add(
            IngestItem(
                org_id=connector.org_id,
                connector_id=connector.id,
                external_ref=b.source_id,
                kind=IngestKind.note.value,
                note_id=b.note_id,
                payload_sha256=b"",
                last_outcome=IngestOutcome.unchanged.value,
                response_snapshot={"taken_over_from": b.external_ref},
                # No part is the sync's: the delivered note is one body, and
                # no fingerprint is known until the sync reads the recording,
                # which it does as soon as it can because the audio the zap
                # never carried is missing.
                pull_state={"parts": {}, "adopted": True, "missing": ["audio"]},
                recheck_until=recheck_until,
            )
        )
    await session.flush()
    return out


@dataclass(frozen=True, slots=True)
class Leftover:
    """A delivered note no recording of the pull connector is bound to: the
    person decides whether to merge it into the pulled note or delete it."""

    note_id: uuid.UUID
    title: str | None
    external_ref: str


@dataclass(frozen=True, slots=True)
class Tally:
    """Where a takeover stands, read from the rows rather than from a run:
    ``adopted`` delivered notes a recording of the pull connector is bound
    to, ``not_adopted`` delivered notes none is (yet), and which those are."""

    adopted: int
    not_adopted: int
    leftovers: tuple[Leftover, ...] = ()


async def tallies(
    session: AsyncSession, connectors: Sequence[IngestConnector]
) -> dict[uuid.UUID, Tally]:
    """The takeover tally of every pull connector in ``connectors`` that
    takes one over. A per-run counter was overwritten by the next run, so the
    person never saw what the first one bound: this is a fact of the items,
    true whenever it is read. Only notes that still exist count: one the
    person merged into the pulled note, or deleted, has been dealt with. A
    connector whose replaced connector is gone has no tally: what it
    delivered is no longer there to count."""
    out: dict[uuid.UUID, Tally] = {}
    for c in connectors:
        replaced = c.takes_over_connector_id
        if replaced is None or c.adapter is None:
            continue
        delivered = {
            note_id: (title, external_ref)
            for note_id, title, external_ref in (
                await session.execute(
                    select(Note.id, Note.title, IngestItem.external_ref)
                    .join(Note, Note.id == IngestItem.note_id)
                    .where(
                        IngestItem.connector_id == replaced,
                        IngestItem.external_ref.startswith(f"{c.adapter}:"),
                        Note.deleted_at.is_(None),
                    )
                    .order_by(IngestItem.created_at, IngestItem.external_ref)
                )
            ).tuples()
        }
        if not delivered and await session.get(IngestConnector, replaced) is None:
            continue
        mine = set(
            (
                await session.execute(
                    select(IngestItem.note_id).where(
                        IngestItem.connector_id == c.id, IngestItem.note_id.is_not(None)
                    )
                )
            ).scalars()
        )
        leftovers = tuple(
            Leftover(note_id=n, title=title, external_ref=ref)
            for n, (title, ref) in delivered.items()
            if n not in mine
        )
        out[c.id] = Tally(
            adopted=len(delivered) - len(leftovers),
            not_adopted=len(leftovers),
            leftovers=leftovers,
        )
    return out


__all__ = [
    "TOLERANCE",
    "Binding",
    "Leftover",
    "Plan",
    "Tally",
    "bind_delivered",
    "parse_start",
    "plan",
    "readings",
    "tallies",
]
