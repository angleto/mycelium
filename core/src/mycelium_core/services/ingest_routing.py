"""Routing what an inbound connector delivers by its content (docs/adr/0107).

A connector with ``routing_enabled`` queues every note it creates without a
project named by the sender: the push delivery (``ingest_connectors``) and the
pull sync (``source_sync``) both call :func:`enqueue` in the transaction that
creates the note. The worker then decides each queued item on its own
(:func:`run_due`), so the delivery answers at once whatever the classifier
costs.

**The classifier** compares the note with each project of the workspace. A
note's vector is the normalised mean of the vectors the search index already
stores for its parts (``memory_blobs.embedding``, the local tier), restricted
to the head of each part (``HEAD_CHUNKS``); a project's centroid is the mean of
the vectors of its notes. The score is the cosine between the two. Nothing is
embedded here: the index wrote those vectors when the note was created.

A note counts towards its project's centroid only when a person placed it
there, or it predates the router: a note the router routed and nobody moved
since, or a note waiting in the fallback, is left out, so the router never
learns from its own decisions.

**The decision**, :func:`decide`, is a pure function of the scores:

- moved (``routed``) when the best project is not the fallback, scores at
  least ``MIN_SCORE``, leads the second by at least ``MIN_MARGIN``, and is in
  the connector's allowed list;
- otherwise left in the fallback (``kept``), with the best project recorded
  as the suggestion and the reason.

The thresholds are measured, not chosen: see the comment on ``MIN_SCORE``.

**Idempotent.** An item is decided once, in one transaction that locks it
(``FOR UPDATE SKIP LOCKED``), moves the note and records the decision: a
replica that finds it locked skips it, and one that finds it decided finds
nothing. A re-delivery of the same reference does not queue it again.

**What it skips.** A note that is gone (deleted, or erased, leaving the item
as a tombstone with ``note_id`` NULL) is ``skipped``/``target_gone`` and is
never moved. A note a person already moved out of the fallback is
``skipped``/``placed_by_person``: the person decided first.

What it does not cover: tasks (a task always lands in a project and a move
changes its workflow); notes a sender delivered with a project; re-routing a
note whose content changed after the decision.
"""

from __future__ import annotations

import datetime
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from pgvector.sqlalchemy import Vector
from sqlalchemy import Float, and_, bindparam, exists, func, literal, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.expression import Exists

from mycelium_core.db import tenant_session
from mycelium_core.embed_dims import EMBED_DIM
from mycelium_core.errors import DomainError
from mycelium_core.models.ingest_connector import (
    IngestConnector,
    IngestConnectorRouteProject,
    IngestConnectorTag,
    IngestConnectorTagRole,
    IngestItem,
    RoutingReason,
    RoutingState,
)
from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.models.note import Note
from mycelium_core.models.note_part_index_pointer import NotePartIndexPointer
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.services import audit, notes, worker_scope
from mycelium_core.services.note_effective import effective_note_clause

_log = logging.getLogger("mycelium.ingest_routing")

#: The classifier and its version, recorded on every decision and on the
#: feedback a later move writes. A change to the vector, the centroid or the
#: thresholds is a new version.
MODEL_VERSION = "centroid-bge-m3-head1-v1"

#: How much of each part makes the note's vector: its first chunk only. The
#: head of a part carries its topic (a recording's summary is a part of its
#: own, and so is the head of its transcript); the tail of a long transcript
#: adds cost and drifts. Measured with the same restriction (docs/adr/0107).
HEAD_CHUNKS = 1

#: A project needs this many notes, other than the one being routed, to have
#: a centroid worth comparing with.
MIN_NOTES = 3

#: The thresholds a move must clear, measured on one workspace of 273 notes
#: (217 with a project), leave-one-out, against the project each note is in
#: now (docs/adr/0107). At these two values the router moved 41% of the
#: labelled notes and 95.5% of the moves were right (85/89, 95% Wilson
#: interval 0.89 to 0.98); chosen on one half of the notes and measured on the
#: other, over 20 splits, the same rule moved 40% at 93% precision. No pair of
#: thresholds certified 90% at the interval's lower bound with useful
#: coverage: the set is too small for that, and the recordings within it (9
#: with a project) are too few to measure on their own. Hence the guard on
#: the allowed projects, routing off by default, and the feedback every
#: person's move writes, which is the set the next measurement reads.
MIN_SCORE = 0.72
MIN_MARGIN = 0.035

#: A note with no vector yet (the index embeds with a deadline and a sweep
#: fills the rest) is looked at again after this long, this many times, and
#: then kept with ``no_embedding``.
RETRY_DELAY = datetime.timedelta(minutes=10)
MAX_ATTEMPTS = 6

#: A pulled recording still missing its summary or transcript is decided when
#: they arrive or when its re-check window closes, whichever comes first, and
#: looked at again this often meanwhile.
AWAIT_SECTIONS_DELAY = datetime.timedelta(minutes=30)
_TEXT_SECTIONS = frozenset({"summary", "transcript"})

_VECTOR = Vector(EMBED_DIM)


def _now() -> datetime.datetime:
    return datetime.datetime.now(tz=datetime.UTC)


# --- queueing ------------------------------------------------------------------


def enqueue(item: IngestItem, *, fallback_project_id: uuid.UUID | None) -> None:
    """Queue a note just created by a routing connector. Called in the
    transaction of the creation, so a rolled-back delivery queues nothing."""
    item.routing_state = RoutingState.pending.value
    item.routing_fallback_project_id = fallback_project_id
    item.routing_due_at = _now()
    item.routing_attempts = 0


# --- the classifier --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Candidate:
    project_id: uuid.UUID
    score: float
    notes: int


def _left_where_the_router_put_it() -> Exists:
    """A note whose current project is the one the router left it in: its
    label is the router's, not a person's. ``NoteTag.tag_id`` is the note's
    current project in the query this is used in."""
    return exists().where(
        IngestItem.note_id == NoteTag.note_id,
        or_(
            and_(
                IngestItem.routing_state == RoutingState.routed.value,
                IngestItem.routing_suggested_project_id == NoteTag.tag_id,
            ),
            and_(
                IngestItem.routing_state.in_([RoutingState.pending.value, RoutingState.kept.value]),
                IngestItem.routing_fallback_project_id == NoteTag.tag_id,
            ),
        ),
    )


async def note_vector(
    session: AsyncSession, *, org_id: uuid.UUID, note_id: uuid.UUID
) -> object | None:
    """The note's vector, or None while none of its head chunks is embedded."""
    stmt = (
        select(func.l2_normalize(func.avg(MemoryBlob.embedding, type_=_VECTOR), type_=_VECTOR))
        .select_from(NotePartIndexPointer)
        .join(
            MemoryBlob,
            and_(
                MemoryBlob.id == NotePartIndexPointer.blob_id,
                MemoryBlob.org_id == NotePartIndexPointer.org_id,
            ),
        )
        .where(
            NotePartIndexPointer.org_id == org_id,
            NotePartIndexPointer.note_id == note_id,
            NotePartIndexPointer.chunk_index < HEAD_CHUNKS,
            MemoryBlob.embedding.is_not(None),
        )
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def score_projects(
    session: AsyncSession, *, org_id: uuid.UUID, note_id: uuid.UUID
) -> list[Candidate] | None:
    """Every project with at least ``MIN_NOTES`` other notes, by cosine to the
    note, best first. None when the note has no vector yet."""
    qv = await note_vector(session, org_id=org_id, note_id=note_id)
    if qv is None:
        return None
    per_note = (
        select(
            NoteTag.tag_id.label("project_id"),
            func.l2_normalize(func.avg(MemoryBlob.embedding, type_=_VECTOR), type_=_VECTOR).label(
                "v"
            ),
        )
        .select_from(NotePartIndexPointer)
        .join(
            MemoryBlob,
            and_(
                MemoryBlob.id == NotePartIndexPointer.blob_id,
                MemoryBlob.org_id == NotePartIndexPointer.org_id,
            ),
        )
        .join(Note, Note.id == NotePartIndexPointer.note_id)
        .join(NoteTag, NoteTag.note_id == NotePartIndexPointer.note_id)
        .join(Tag, and_(Tag.id == NoteTag.tag_id, Tag.kind == TagKind.project))
        .where(
            NotePartIndexPointer.org_id == org_id,
            NotePartIndexPointer.note_id != note_id,
            NotePartIndexPointer.chunk_index < HEAD_CHUNKS,
            MemoryBlob.embedding.is_not(None),
            effective_note_clause(),
            ~_left_where_the_router_put_it(),
        )
        .group_by(NotePartIndexPointer.note_id, NoteTag.tag_id)
        .subquery()
    )
    centroid = func.avg(per_note.c.v, type_=_VECTOR)
    cosine = literal(1.0, Float) - centroid.op("<=>", return_type=Float)(
        bindparam("q", qv, type_=_VECTOR)
    )
    rows = (
        await session.execute(
            select(per_note.c.project_id, cosine.label("score"), func.count().label("n"))
            .group_by(per_note.c.project_id)
            .having(func.count() >= MIN_NOTES)
            .order_by(cosine.desc(), per_note.c.project_id)
        )
    ).all()
    return [Candidate(project_id=r[0], score=float(r[1]), notes=int(r[2])) for r in rows]


# --- the decision ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Decision:
    state: RoutingState
    reason: RoutingReason
    score: float | None = None
    margin: float | None = None
    suggested_project_id: uuid.UUID | None = None


def decide(
    candidates: Sequence[Candidate],
    *,
    allowed: frozenset[uuid.UUID],
    fallback_project_id: uuid.UUID | None,
) -> Decision:
    """What the router does with a note, from the scores alone. The
    thresholds come first, so ``fallback_best`` and ``not_allowed`` both mean
    the router was confident: in the fallback itself, or in a project the
    connector does not allow."""
    if not candidates:
        return Decision(RoutingState.kept, RoutingReason.no_candidates)
    best = candidates[0]
    second = candidates[1].score if len(candidates) > 1 else 0.0
    score, margin = best.score, best.score - second
    if score < MIN_SCORE or margin < MIN_MARGIN:
        state, reason = RoutingState.kept, RoutingReason.below_threshold
    elif best.project_id == fallback_project_id:
        state, reason = RoutingState.kept, RoutingReason.fallback_best
    elif best.project_id not in allowed:
        state, reason = RoutingState.kept, RoutingReason.not_allowed
    else:
        state, reason = RoutingState.routed, RoutingReason.confident
    return Decision(state, reason, score, margin, best.project_id)


# --- reading a decision ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class NoteRouting:
    connector_id: uuid.UUID
    connector_name: str
    state: RoutingState
    reason: RoutingReason | None
    score: float | None
    margin: float | None
    model: str | None
    suggested_project_id: uuid.UUID | None
    fallback_project_id: uuid.UUID | None
    decided_at: datetime.datetime | None


async def routing_of_note(session: AsyncSession, *, note_id: uuid.UUID) -> NoteRouting | None:
    """The routing decision about a note, when a connector with routing on
    delivered it. A note two connectors delivered (a pull connector took a
    push one over) shows the latest item that was queued."""
    row = (
        await session.execute(
            select(IngestItem, IngestConnector.name)
            .join(IngestConnector, IngestConnector.id == IngestItem.connector_id)
            .where(IngestItem.note_id == note_id, IngestItem.routing_state.is_not(None))
            .order_by(IngestItem.created_at.desc(), IngestItem.id)
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    item, name = row
    return NoteRouting(
        connector_id=item.connector_id,
        connector_name=name,
        state=RoutingState(item.routing_state),
        reason=RoutingReason(item.routing_reason) if item.routing_reason else None,
        score=item.routing_score,
        margin=item.routing_margin,
        model=item.routing_model,
        suggested_project_id=item.routing_suggested_project_id,
        fallback_project_id=item.routing_fallback_project_id,
        decided_at=item.routing_decided_at,
    )


# --- the worker --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Due:
    item_id: uuid.UUID
    org_id: uuid.UUID
    connector_id: uuid.UUID
    acting_user_id: uuid.UUID


_DUE_SQL = text(
    """
    SELECT i.id, i.org_id, i.connector_id, c.acting_user_id
      FROM ingest_items i
      JOIN ingest_connectors c ON c.id = i.connector_id
     WHERE i.org_id = :org
       AND i.routing_state = 'pending'
       AND i.routing_due_at <= now()
     ORDER BY i.routing_due_at
     LIMIT :n
    """
)


async def due(limit: int = 20) -> list[Due]:
    """Queued items whose time has come, across workspaces. Not a claim: each
    item is claimed by :func:`route_one`, which locks it."""
    out: list[Due] = []
    for org_id, member in await worker_scope.workspaces_with_owner():
        if len(out) >= limit:
            break
        async with tenant_session(str(org_id), str(member), actor_kind="system") as s:
            rows = (await s.execute(_DUE_SQL, {"org": org_id, "n": limit - len(out)})).all()
        out.extend(Due(r[0], r[1], r[2], r[3]) for r in rows)
    return out


async def _allowed(session: AsyncSession, connector_id: uuid.UUID) -> frozenset[uuid.UUID]:
    rows = await session.execute(
        select(IngestConnectorRouteProject.project_tag_id).where(
            IngestConnectorRouteProject.connector_id == connector_id
        )
    )
    return frozenset(rows.scalars().all())


def _sections_awaited_until(item: IngestItem, now: datetime.datetime) -> datetime.datetime | None:
    """Until when a pulled recording whose summary or transcript has not
    arrived may still receive it; None when nothing is awaited."""
    missing = set((item.pull_state or {}).get("missing") or ())
    if missing & _TEXT_SECTIONS and item.recheck_until is not None and item.recheck_until > now:
        return item.recheck_until
    return None


def _record(item: IngestItem, decision: Decision, now: datetime.datetime) -> None:
    item.routing_state = decision.state.value
    item.routing_reason = decision.reason.value
    item.routing_score = decision.score
    item.routing_margin = decision.margin
    item.routing_suggested_project_id = decision.suggested_project_id
    item.routing_model = MODEL_VERSION
    item.routing_decided_at = now
    item.routing_due_at = None
    item.version += 1


async def _unplaced_tags(session: AsyncSession, connector_id: uuid.UUID) -> list[uuid.UUID]:
    """The connector's ``unplaced`` tags that are not also ``default`` ones:
    what it added only because the item fell into the fallback."""
    rows = await session.execute(
        select(IngestConnectorTag.tag_id, IngestConnectorTag.role).where(
            IngestConnectorTag.connector_id == connector_id
        )
    )
    by_role: dict[str, set[uuid.UUID]] = {}
    for tag_id, role in rows.all():
        by_role.setdefault(role, set()).add(tag_id)
    return sorted(
        by_role.get(IngestConnectorTagRole.unplaced.value, set())
        - by_role.get(IngestConnectorTagRole.default.value, set()),
        key=str,
    )


async def _decide_and_apply(
    session: AsyncSession, *, item: IngestItem, connector: IngestConnector
) -> RoutingState | None:
    """Decide one locked, pending item. None: not decided yet, looked at again
    later."""
    now = _now()
    org_id, actor_id = connector.org_id, connector.acting_user_id
    note = await session.get(Note, item.note_id) if item.note_id is not None else None
    if note is None or note.deleted_at is not None:
        _record(item, Decision(RoutingState.skipped, RoutingReason.target_gone), now)
        return RoutingState.skipped
    if not connector.routing_enabled or connector.revoked_at is not None:
        _record(item, Decision(RoutingState.kept, RoutingReason.disabled), now)
        return RoutingState.kept
    current = await notes.project_tag_for_note(session, note_id=note.id)
    if current != item.routing_fallback_project_id:
        _record(item, Decision(RoutingState.skipped, RoutingReason.placed_by_person), now)
        return RoutingState.skipped
    until = _sections_awaited_until(item, now)
    if until is not None:
        item.routing_due_at = min(until, now + AWAIT_SECTIONS_DELAY)
        return None
    candidates = await score_projects(session, org_id=org_id, note_id=note.id)
    if candidates is None:
        item.routing_attempts += 1
        if item.routing_attempts < MAX_ATTEMPTS:
            item.routing_due_at = now + RETRY_DELAY
            return None
        _record(item, Decision(RoutingState.kept, RoutingReason.no_embedding), now)
        return RoutingState.kept
    decision = decide(
        candidates,
        allowed=await _allowed(session, connector.id),
        fallback_project_id=item.routing_fallback_project_id,
    )
    if decision.state is RoutingState.routed and decision.suggested_project_id is not None:
        await notes.attach_tag(
            session,
            org_id=org_id,
            actor_id=actor_id,
            note_id=note.id,
            tag_id=decision.suggested_project_id,
        )
        # The unplaced tags say "fell into the fallback" (docs/adr/0092); a
        # routed note did not, so it loses them.
        for tag_id in await _unplaced_tags(session, connector.id):
            await notes.detach_tag(
                session, org_id=org_id, actor_id=actor_id, note_id=note.id, tag_id=tag_id
            )
    _record(item, decision, now)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="ingest_item",
        entity_id=item.id,
        action="route",
        diff={
            "note_id": str(note.id),
            "state": decision.state.value,
            "reason": decision.reason.value,
            "score": decision.score,
            "margin": decision.margin,
            "suggested_project_id": str(decision.suggested_project_id)
            if decision.suggested_project_id
            else None,
            "fallback_project_id": str(item.routing_fallback_project_id)
            if item.routing_fallback_project_id
            else None,
            "model": MODEL_VERSION,
            "candidates": [
                {"project_id": str(c.project_id), "score": round(c.score, 4), "notes": c.notes}
                for c in candidates[:3]
            ],
        },
    )
    return decision.state


async def route_one(job: Due) -> RoutingState | None:
    """Claim and decide one item, as the connector's person, in one
    transaction. None when another replica holds it, it was already decided,
    or it is not ready yet."""
    async with tenant_session(
        str(job.org_id),
        str(job.acting_user_id),
        actor_kind="ingest_connector",
        actor_subject_id=str(job.connector_id),
    ) as s:
        item = (
            await s.execute(
                select(IngestItem)
                .where(
                    IngestItem.id == job.item_id,
                    IngestItem.routing_state == RoutingState.pending.value,
                    IngestItem.routing_due_at <= func.now(),
                )
                .with_for_update(skip_locked=True)
            )
        ).scalar_one_or_none()
        if item is None:
            return None
        connector = await s.get(IngestConnector, item.connector_id)
        if connector is None:  # the item cascades with its connector
            return None
        return await _decide_and_apply(s, item=item, connector=connector)


async def _defer_after_failure(job: Due) -> None:
    """A decision that raised (the person lost access, a project vanished
    mid-move) rolled back whole. Count it, look again later, and after
    ``MAX_ATTEMPTS`` keep the note where it is, so one item cannot be retried
    on every pass for ever."""
    async with tenant_session(
        str(job.org_id),
        str(job.acting_user_id),
        actor_kind="ingest_connector",
        actor_subject_id=str(job.connector_id),
    ) as s:
        item = (
            await s.execute(
                select(IngestItem)
                .where(
                    IngestItem.id == job.item_id,
                    IngestItem.routing_state == RoutingState.pending.value,
                )
                .with_for_update(skip_locked=True)
            )
        ).scalar_one_or_none()
        if item is None:
            return
        item.routing_attempts += 1
        if item.routing_attempts < MAX_ATTEMPTS:
            item.routing_due_at = _now() + RETRY_DELAY
        else:
            _record(item, Decision(RoutingState.kept, RoutingReason.failed), _now())


async def run_due(limit: int = 20) -> int:
    """One pass of the worker. Returns how many items it decided."""
    decided = 0
    for job in await due(limit):
        try:
            if await route_one(job) is not None:
                decided += 1
        except DomainError:
            _log.exception("ingest routing: item %s could not be decided", job.item_id)
            await _defer_after_failure(job)
    return decided


__all__ = [
    "HEAD_CHUNKS",
    "MAX_ATTEMPTS",
    "MIN_MARGIN",
    "MIN_NOTES",
    "MIN_SCORE",
    "MODEL_VERSION",
    "Candidate",
    "Decision",
    "Due",
    "NoteRouting",
    "decide",
    "due",
    "enqueue",
    "note_vector",
    "route_one",
    "routing_of_note",
    "run_due",
    "score_projects",
]
