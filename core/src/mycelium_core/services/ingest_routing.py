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

Only vectors of a model with a :class:`Calibration` are read, the note's and
the centroids' alike: the thresholds are cosines measured on one model, and
on another model's vectors they mean nothing. A note with no vector of a
calibrated model is retried, then kept with ``no_embedding``. The decision
records the calibration's version, which names the model.

A note a routing connector delivered counts towards its project's centroid
only while the latest recorded move of it was a person's, into the project
it is in (``routing_feedback.labelled_by_person``). A note the router routed
and nobody moved since, one waiting in the fallback, and one an agent moved
are left out, so the router never learns from its own decisions or another
model's. Every other note counts: it predates the router or came another way.

**The decision**, :func:`decide`, is a pure function of the scores:

- moved (``routed``) when the best project is not the fallback, scores at
  least the calibration's ``min_score``, leads the second by at least its
  ``min_margin``, and is in the connector's allowed list and not archived;
- otherwise left in the fallback (``kept``), with the best project recorded
  as the suggestion and the reason.

The thresholds are measured, not chosen: see the comment on ``MIN_SCORE``.

**Idempotent.** The note is scored in a transaction that locks nothing; the
item is then decided once, in a transaction that locks the note and then the
item (``FOR UPDATE SKIP LOCKED``), moves the note and records the decision:
a replica that finds the item locked skips it, and one that finds it decided
finds nothing. The note before the item is the order of the erasure and of
every move (:func:`route_one`). A re-delivery of the same reference does not
queue it again.

**What it skips.** A note that is gone (deleted, or erased, leaving the item
as a tombstone with ``note_id`` NULL) is ``skipped``/``target_gone`` and is
never moved. A note somebody already moved out of the fallback is
``skipped``/``placed_by_person``: they decided first. That holds while the
router scores, too: both are checked again under the note's row lock, so a
move or an erasure committed while the note was scored wins.

**One item cannot stall the queue.** Whatever a decision raises (a domain
refusal, a statement timeout, a deadlock), its transaction rolls back, the
item is deferred and counted, and the pass goes on to the next item.

What it does not cover: tasks (a task always lands in a project and a move
changes its workflow); notes a sender delivered with a project; re-routing a
note whose content changed after the decision.
"""

from __future__ import annotations

import datetime
import logging
import uuid
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

from pgvector.sqlalchemy import Vector
from sqlalchemy import Float, Select, and_, bindparam, exists, func, literal, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from mycelium_core.db import tenant_session
from mycelium_core.embed_dims import EMBED_DIM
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
from mycelium_core.models.tag import TAG_ACTIVE, Tag, TagKind
from mycelium_core.services import audit, notes, routing_feedback, worker_scope
from mycelium_core.services.note_effective import effective_note_clause

_log = logging.getLogger("mycelium.ingest_routing")

#: How much of each part makes the note's vector: its first chunk only. The
#: head of a part carries its topic (a recording's summary is a part of its
#: own, and so is the head of its transcript); the tail of a long transcript
#: adds cost and drifts. Measured with the same restriction (docs/adr/0107).
HEAD_CHUNKS = 1

#: A project needs this many notes, other than the one being routed, to have
#: a centroid worth comparing with.
MIN_NOTES = 3

#: The thresholds a move must clear on bge-m3 vectors, measured with
#: ``scripts/eval_ingest_routing.py`` (docs/adr/0107) on one workspace of 273
#: notes (217 in a project), embedded as the index embeds them: the head
#: chunk of each part cut by the indexer's chunker, at the production window
#: of 2048 tokens. Leave-one-out against the project each note is in, with
#: the recorder's fallback project as the fallback: at these two values 104
#: notes move (48%) and 99 are right (0.952, 95% Wilson 0.892 to 0.979).
#: Chosen on one half and measured on the other, 20 splits each way, the
#: same rule moves 41% at 0.916, interval at one half's size 0.79 to 0.97.
#: Neither certifies 90% at the lower bound, and on the 9 recordings with a
#: project it moves 5 and 2 are wrong (two confusable client projects):
#: hence routing off by default, the allowed list, and the feedback every
#: move writes, which is the set the next measurement reads.
MIN_SCORE = 0.73
MIN_MARGIN = 0.03


@dataclass(frozen=True, slots=True)
class Calibration:
    """The thresholds measured on one embedding model's vectors."""

    #: ``memory_blobs.model_id`` of the vectors the thresholds were measured on.
    model_id: str
    min_score: float
    min_margin: float

    @property
    def version(self) -> str:
        """Recorded on every decision and on the feedback a later move
        writes. A change to the vector, the centroid or the thresholds is a
        new revision here."""
        return f"centroid-head{HEAD_CHUNKS}-v2:{self.model_id}"


#: The models the router reads vectors of, the first preferred when a note
#: has vectors of two (during an embedding migration): the production local
#: tier's model, measured at the window it embeds with
#: (``embedder_max_seq_tokens``).
CALIBRATIONS: dict[str, Calibration] = {
    "BAAI/bge-m3": Calibration("BAAI/bge-m3", min_score=MIN_SCORE, min_margin=MIN_MARGIN),
}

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


class Scores(tuple[Candidate, ...]):
    """The candidates, best first, carrying the calibration whose model's
    vectors produced them: a sequence of candidates like any other, so a
    caller that only ranks needs nothing else."""

    calibration: Calibration

    def __new__(cls, calibration: Calibration, candidates: Sequence[Candidate]) -> Scores:
        out = super().__new__(cls, candidates)
        out.calibration = calibration
        return out


def _not_a_label() -> ColumnElement[bool]:
    """A note a routing connector delivered whose current project no person
    chose: placed by the router, left in the fallback, or moved by an agent.
    ``NoteTag`` is the note's current project in the query this is used in."""
    return and_(
        exists().where(
            IngestItem.note_id == NoteTag.note_id, IngestItem.routing_state.is_not(None)
        ),
        ~routing_feedback.labelled_by_person(NoteTag.note_id, NoteTag.tag_id),
    )


async def note_vector(
    session: AsyncSession, *, org_id: uuid.UUID, note_id: uuid.UUID
) -> tuple[Calibration, object] | None:
    """The note's vector with the calibration of the model it was read from,
    or None while none of its head chunks has a vector of a calibrated
    model. Vectors of two models are never averaged together."""
    stmt = (
        select(
            MemoryBlob.model_id,
            func.l2_normalize(func.avg(MemoryBlob.embedding, type_=_VECTOR), type_=_VECTOR),
        )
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
            MemoryBlob.model_id.in_(list(CALIBRATIONS)),
        )
        .group_by(MemoryBlob.model_id)
    )
    by_model: dict[str | None, object] = {
        m: v for m, v in (await session.execute(stmt)).tuples().all()
    }
    for model_id, calibration in CALIBRATIONS.items():
        if model_id in by_model:
            return calibration, by_model[model_id]
    return None


async def score_projects(
    session: AsyncSession, *, org_id: uuid.UUID, note_id: uuid.UUID
) -> Scores | None:
    """Every project with at least ``MIN_NOTES`` other notes, by cosine to the
    note, best first, all on the vectors of one calibrated model. None when
    the note has no vector of a calibrated model yet."""
    found = await note_vector(session, org_id=org_id, note_id=note_id)
    if found is None:
        return None
    calibration, qv = found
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
            MemoryBlob.model_id == calibration.model_id,
            effective_note_clause(),
            ~_not_a_label(),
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
    return Scores(
        calibration,
        [Candidate(project_id=r[0], score=float(r[1]), notes=int(r[2])) for r in rows],
    )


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
    calibration: Calibration,
    allowed: frozenset[uuid.UUID],
    fallback_project_id: uuid.UUID | None,
) -> Decision:
    """What the router does with a note, from the scores alone. The
    thresholds come first, so ``fallback_best`` and ``not_allowed`` both mean
    the router was confident: in the fallback itself, or in a project the
    connector does not allow (an archived one is not in ``allowed``)."""
    if not candidates:
        return Decision(RoutingState.kept, RoutingReason.no_candidates)
    best = candidates[0]
    second = candidates[1].score if len(candidates) > 1 else 0.0
    score, margin = best.score, best.score - second
    if score < calibration.min_score or margin < calibration.min_margin:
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
    """The connector's allowed projects that are still in use: archiving a
    project stops it receiving notes without anybody editing the list."""
    rows = await session.execute(
        select(IngestConnectorRouteProject.project_tag_id)
        .join(Tag, Tag.id == IngestConnectorRouteProject.project_tag_id)
        .where(
            IngestConnectorRouteProject.connector_id == connector_id,
            Tag.status == TAG_ACTIVE,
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


def _record(
    item: IngestItem,
    decision: Decision,
    now: datetime.datetime,
    calibration: Calibration | None = None,
) -> None:
    """``calibration`` is None for a decision no score was computed for."""
    item.routing_state = decision.state.value
    item.routing_reason = decision.reason.value
    item.routing_score = decision.score
    item.routing_margin = decision.margin
    item.routing_suggested_project_id = decision.suggested_project_id
    item.routing_model = calibration.version if calibration is not None else None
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


def _due_item(job: Due) -> Select[tuple[IngestItem]]:
    return select(IngestItem).where(
        IngestItem.id == job.item_id,
        IngestItem.routing_state == RoutingState.pending.value,
        IngestItem.routing_due_at <= func.now(),
    )


def _connector_session(job: Due) -> AbstractAsyncContextManager[AsyncSession]:
    """The connector's person, as the connector: the session every read and
    write of the router runs in."""
    return tenant_session(
        str(job.org_id),
        str(job.acting_user_id),
        actor_kind="ingest_connector",
        actor_subject_id=str(job.connector_id),
    )


async def _gate(
    session: AsyncSession,
    *,
    item: IngestItem,
    connector: IngestConnector,
    note: Note | None,
    now: datetime.datetime,
) -> Decision | datetime.datetime | None:
    """What settles a pending item before any score: a decision to record
    (the note is gone, routing is off, a person placed it), a time to look
    again (a recording's text is still arriving), or None when the note is
    to be scored. A read: the scoring transaction asks it to know whether to
    score, the deciding one asks it again under the locks.

    Somebody placed the note when it is no longer in the fallback, or when a
    move of it was recorded while the item was pending, wherever it ended:
    a person who moved the note away and back into the fallback put it
    there, and the router's later move would overwrite that. Comparing only
    the current project with the fallback missed exactly that round trip.
    The move is read from the feedback it wrote, which is the record of
    every move but the connector's own and the system's
    (:mod:`routing_feedback`); a read needs no lock beyond the note's, which
    every move holds while it writes its row."""
    if note is None or note.deleted_at is not None:
        return Decision(RoutingState.skipped, RoutingReason.target_gone)
    if not connector.routing_enabled or connector.revoked_at is not None:
        return Decision(RoutingState.kept, RoutingReason.disabled)
    current = await notes.project_tag_for_note(session, note_id=note.id)
    if current != item.routing_fallback_project_id or await routing_feedback.moved_while_pending(
        session, note_id=note.id, item_id=item.id
    ):
        return Decision(RoutingState.skipped, RoutingReason.placed_by_person)
    until = _sections_awaited_until(item, now)
    if until is not None:
        return min(until, now + AWAIT_SECTIONS_DELAY)
    return None


@dataclass(frozen=True, slots=True)
class _Scored:
    """What the scoring transaction read: the note it scored and its scores,
    None when the note has no vector of a calibrated model yet."""

    note_id: uuid.UUID
    scores: Scores | None


async def _score(job: Due) -> _Scored | None:
    """Score the item's note in a transaction that takes no row lock, so the
    vector queries hold nothing anybody else waits on. None when there is
    nothing to score: the item is not due, or :func:`_gate` settles it."""
    async with _connector_session(job) as s:
        item = (await s.execute(_due_item(job))).scalar_one_or_none()
        if item is None or item.note_id is None:
            return None
        connector = await s.get(IngestConnector, item.connector_id)
        if connector is None:
            return None
        note = await s.get(Note, item.note_id)
        if await _gate(s, item=item, connector=connector, note=note, now=_now()) is not None:
            return None
        return _Scored(
            item.note_id,
            await score_projects(s, org_id=connector.org_id, note_id=item.note_id),
        )


async def _decide_and_apply(
    session: AsyncSession,
    *,
    item: IngestItem,
    connector: IngestConnector,
    note: Note | None,
    scored: _Scored | None,
) -> RoutingState | None:
    """Decide one pending item, with the note and the item locked. None: not
    decided yet, looked at again later."""
    now = _now()
    org_id, actor_id = connector.org_id, connector.acting_user_id
    gate = await _gate(session, item=item, connector=connector, note=note, now=now)
    if isinstance(gate, Decision):
        _record(item, gate, now)
        return gate.state
    if gate is not None:
        item.routing_due_at = gate
        return None
    if note is None or scored is None or scored.note_id != note.id:
        # Placed, disabled or awaited when it was scored, ready now: it is
        # still due, and the next pass scores it. (A note that is gone never
        # gets here: the gate settles it.)
        return None
    scores = scored.scores
    if scores is None:
        item.routing_attempts += 1
        if item.routing_attempts < MAX_ATTEMPTS:
            item.routing_due_at = now + RETRY_DELAY
            return None
        _record(item, Decision(RoutingState.kept, RoutingReason.no_embedding), now)
        return RoutingState.kept
    calibration, candidates = scores.calibration, list(scores)
    decision = decide(
        candidates,
        calibration=calibration,
        allowed=await _allowed(session, connector.id),
        fallback_project_id=item.routing_fallback_project_id,
    )
    if decision.state is RoutingState.routed and decision.suggested_project_id is not None:
        moved = await notes.move_if_in(
            session,
            org_id=org_id,
            actor_id=actor_id,
            note_id=note.id,
            from_project=item.routing_fallback_project_id,
            to_project=decision.suggested_project_id,
        )
        if not moved:  # the gate above holds the note's lock: not expected
            _record(item, Decision(RoutingState.skipped, RoutingReason.placed_by_person), now)
            return RoutingState.skipped
        # The unplaced tags say "fell into the fallback" (docs/adr/0092); a
        # routed note did not, so it loses them.
        for tag_id in await _unplaced_tags(session, connector.id):
            await notes.detach_tag(
                session, org_id=org_id, actor_id=actor_id, note_id=note.id, tag_id=tag_id
            )
    _record(item, decision, now, calibration)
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
            "model": calibration.version,
            "candidates": [
                {"project_id": str(c.project_id), "score": round(c.score, 4), "notes": c.notes}
                for c in candidates[:3]
            ],
        },
    )
    return decision.state


async def route_one(job: Due) -> RoutingState | None:
    """Decide one item, as the connector's person. None when another replica
    holds it, it was already decided, or it is not ready yet.

    Two transactions. The first scores the note and locks nothing
    (:func:`_score`). The second locks the note, then the item, asks
    :func:`_gate` again and applies the decision, so a move or an erasure
    committed while the note was scored wins.

    **Lock order: the note, then the item, then the note's blobs.** It is
    the erasure's and the purge's (``note_erasure.gdpr_erase_note`` and
    ``trash.purge_rows`` lock the note before they drop its blobs; the row
    delete then writes the item) and every move's (``tag_assignment`` locks
    the note and re-scopes its blobs; the feedback a move writes reads the
    item without locking it). The router held the item
    across the scoring and then asked for the note, and an erasure started
    meanwhile deadlocked with it, every time; Postgres cancelled the
    erasure. The item is taken ``SKIP LOCKED``, so the router never waits on
    it while holding the note: a re-delivery of the same reference locks
    the item and then writes the note, the other order, and finds the router
    gone rather than waiting on it. The item stays due and the next pass
    decides it.

    What it costs: two replicas can both score one item; the second waits
    on the note, then finds the item decided."""
    scored = await _score(job)
    async with _connector_session(job) as s:
        note_id = scored.note_id if scored is not None else None
        if note_id is None:
            note_id = (
                await s.execute(select(IngestItem.note_id).where(IngestItem.id == job.item_id))
            ).scalar_one_or_none()
        note = (
            (
                await s.execute(select(Note).where(Note.id == note_id).with_for_update(of=Note))
            ).scalar_one_or_none()
            if note_id is not None
            else None
        )
        item = (
            await s.execute(_due_item(job).with_for_update(skip_locked=True))
        ).scalar_one_or_none()
        if item is None:
            return None
        if item.note_id != note_id:
            # Erased between the two reads (the foreign key set it NULL):
            # the gate reads the note as gone. Anything else is looked at
            # again on the next pass, with the note it names now.
            if item.note_id is not None:
                return None
            note = None
        connector = await s.get(IngestConnector, item.connector_id)
        if connector is None:  # the item cascades with its connector
            return None
        return await _decide_and_apply(s, item=item, connector=connector, note=note, scored=scored)


async def _defer_after_failure(job: Due) -> None:
    """A decision that raised (the person lost access, a project vanished
    mid-move) rolled back whole. Count it, look again later, and after
    ``MAX_ATTEMPTS`` keep the note where it is, so one item cannot be retried
    on every pass for ever."""
    async with _connector_session(job) as s:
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
    """One pass of the worker. Returns how many items it decided.

    Each item is isolated: whatever its decision raises, a domain refusal or
    a database error (a statement timeout, a deadlock), rolled back its own
    transaction only, so the item is deferred and the pass goes on. Catching
    domain errors alone let one item that timed out end the pass on every
    poll, ahead of everything queued behind it. A failure to defer is logged
    and the pass goes on too: the item is still due and is tried again."""
    decided = 0
    for job in await due(limit):
        try:
            if await route_one(job) is not None:
                decided += 1
        except Exception:  # isolated per item, see the docstring
            _log.exception("ingest routing: item %s could not be decided", job.item_id)
            try:
                await _defer_after_failure(job)
            except Exception:  # the item stays due and the next pass retries it
                _log.exception("ingest routing: item %s could not be deferred", job.item_id)
    return decided


__all__ = [
    "CALIBRATIONS",
    "HEAD_CHUNKS",
    "MAX_ATTEMPTS",
    "MIN_MARGIN",
    "MIN_NOTES",
    "MIN_SCORE",
    "Calibration",
    "Candidate",
    "Decision",
    "Due",
    "NoteRouting",
    "Scores",
    "decide",
    "due",
    "enqueue",
    "note_vector",
    "route_one",
    "routing_of_note",
    "run_due",
    "score_projects",
]
