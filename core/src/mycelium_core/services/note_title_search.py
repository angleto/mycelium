"""Note title search: keep the search blob of a note's title in sync with it
(task c0fe1545, docs/adr/0133).

The title of a note is its own source in the index, beside the note's parts
(``note_search``) and its annotations (``comment_search``): one blob per note,
provenance ``('note_title', note_id)``, bound by ``note_title_index_pointer``.
It carries what decides where the note is seen, as a part's blob does: the
note's project as the scalar, the note's tags and the ``note`` channel. The
note's rescope and tag sync reach it through the pointer
(``note_search.rescope_note_blobs``, ``sync_note_blob_tags``).

Not inside the first part's text, which was tried first: that text then
depended on two rows, ``notes`` and ``note_part``, so every writer of either
had to exclude every writer of the other, and a merge or a move that did not
left a stale title or a deadlock.

One writer at a time for a title: :func:`_resync` locks the note's row before
it reads the title. A rename holds that row already, and a move, an erasure
and a purge take it first too, so there is one order and a resync that waited
reads the title that was committed.

Visibility is the search's, not the index's: a soft-deleted note, or one held
at the review gate, keeps the blob, and ``ineffective_source_blob_exclusion``
withholds it. A hard delete erases it by provenance (:func:`sources_of_notes`).
A note at ``index_scope='none'`` has no title indexed.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Iterable
from typing import NamedTuple

from sqlalchemy import delete, event, literal, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, object_session

from mycelium_core.embed_dims import EMBED_DIM
from mycelium_core.models.index_scope import IndexScope
from mycelium_core.models.memory_blob import BlobSource, MemoryBlob, MemoryBlobTag
from mycelium_core.models.note import Note
from mycelium_core.models.note_title_index_pointer import (
    NOTE_TITLE_SOURCE_KIND,
    NoteTitleIndexPointer,
)
from mycelium_core.services import index_ahead
from mycelium_core.services.chunker import Chunk
from mycelium_core.services.fts_language import detect_fts_language

logger = logging.getLogger(__name__)

SOURCE_KIND = NOTE_TITLE_SOURCE_KIND

_DIRTY_KEY = "note_title_search_dirty"


# ---------------------------------------------------------------- marks


def _record_dirty(session: Session | None, note_id: uuid.UUID | None) -> None:
    if session is None or note_id is None:
        return
    session.info.setdefault(_DIRTY_KEY, set()).add(note_id)


def mark_note_title_dirty(session: AsyncSession, note_id: uuid.UUID) -> None:
    """Re-index the note's title at commit. For the Core ``UPDATE`` of a note
    (``notes._note_set``), which fires no mapper event."""
    _record_dirty(session.sync_session, note_id)


@event.listens_for(Note, "after_insert")
def _note_after_insert(  # pyright: ignore[reportUnusedFunction]
    _mapper: object, _connection: object, target: Note
) -> None:
    _record_dirty(object_session(target), target.id)


@event.listens_for(Note, "after_update")
def _note_after_update(  # pyright: ignore[reportUnusedFunction]
    _mapper: object, _connection: object, target: Note
) -> None:
    _record_dirty(object_session(target), target.id)


def sources_of_notes(note_ids: Iterable[uuid.UUID]) -> list[tuple[str, str]]:
    """The provenance of these notes' titles, for a hard delete of the notes
    to erase with its own."""
    return [(SOURCE_KIND, str(nid)) for nid in note_ids]


# ---------------------------------------------------------------- flush


def pending_notes(session: AsyncSession) -> set[uuid.UUID]:
    """The notes whose title :func:`flush_note_title_search_dirty` will index."""
    return set(session.sync_session.info.get(_DIRTY_KEY, set()))


async def flush_note_title_search_dirty(session: AsyncSession) -> None:
    """Process the marks accumulated in this transaction, before commit. Same
    contract as the part and comment flushes, including the window without the
    caller's project perimeter and skipping a session a contained savepoint
    error left unusable."""
    from sqlalchemy.exc import InvalidRequestError

    dirty_ids: set[uuid.UUID] = session.sync_session.info.pop(_DIRTY_KEY, set())
    if not dirty_ids:
        return
    from mycelium_core.db import index_maintenance_scope

    try:
        async with index_maintenance_scope(session):
            for note_id in dirty_ids:
                await _resync(session, note_id)
    except InvalidRequestError as exc:
        logger.warning(
            "note-title resync skipped (session unusable, likely partial savepoint rollback): %s",
            exc,
        )


# ---------------------------------------------------------------- resync


async def _resync(session: AsyncSession, note_id: uuid.UUID) -> None:
    """Bring the title's blob in line with the title.

    - note gone: erase what cites the title
    - not indexed, or untitled: delete its blob
    - same title: nothing
    - otherwise: rewrite the blob in place, or write it
    """
    from mycelium_core.services import note_search

    # FOR NO KEY UPDATE, the lock an UPDATE of the title takes: it excludes a
    # rename, a move and an erasure, and not a part being written, whose
    # foreign key locks the note's key.
    row = (
        await session.execute(
            select(Note.org_id, Note.title, Note.index_scope)
            .where(Note.id == note_id)
            .with_for_update(key_share=True)
        )
    ).one_or_none()
    if row is None:
        from mycelium_core.services.memory import erase_blobs_for_sources

        await erase_blobs_for_sources(session, sources=sources_of_notes([note_id]))
        return
    org_id: uuid.UUID = row.org_id
    title = (row.title or "").strip()
    if not title or IndexScope(row.index_scope) == IndexScope.none:
        # The title's own blob, not what cites it: a memory made from the
        # title still holds its words, and is withheld with the note by that
        # citation.
        own = select(NoteTitleIndexPointer.blob_id).where(NoteTitleIndexPointer.note_id == note_id)
        await session.execute(
            delete(MemoryBlob).where(MemoryBlob.id.in_(own), MemoryBlob.org_id == org_id)
        )
        return
    digest = note_search.content_hash(title)
    pointer = (
        await session.execute(
            select(NoteTitleIndexPointer.blob_id, NoteTitleIndexPointer.content_hash).where(
                NoteTitleIndexPointer.note_id == note_id
            )
        )
    ).one_or_none()
    if pointer is not None and pointer.content_hash == digest:
        return

    chunk = index_ahead.take(session, title) or await _embedded(title)
    if pointer is not None:
        # In place, so a rename keeps the blob's access counters and tags.
        await session.execute(
            update(MemoryBlob)
            .where(MemoryBlob.id == pointer.blob_id, MemoryBlob.org_id == org_id)
            .values(
                text=title,
                fts_language=detect_fts_language(title),
                embedding=chunk.vector,
                model_id=chunk.model_id,
                dim=EMBED_DIM,
                # The hosted vector is the old title's: the embedding sweep
                # writes the new one where it finds none.
                embedding_hosted=None,
                model_id_hosted=None,
                dim_hosted=None,
            )
        )
        await session.execute(
            update(NoteTitleIndexPointer)
            .where(NoteTitleIndexPointer.note_id == note_id)
            .values(content_hash=digest)
        )
        # And with the facets the note got since, as an edit does for a part.
        await note_search.add_missing_blob_tags(
            session,
            org_id=org_id,
            blob_ids=[pointer.blob_id],
            tag_ids=await note_search.index_tag_ids(session, org_id=org_id, note_id=note_id),
        )
        return

    blob_id = uuid.uuid4()
    session.add(
        MemoryBlob(
            id=blob_id,
            org_id=org_id,
            project_id=await note_search.project_of_note(session, note_id=note_id),
            namespace="note",
            text=title,
            fts_language=detect_fts_language(title),
            embedding=chunk.vector,
            model_id=chunk.model_id,
            dim=EMBED_DIM,
        )
    )
    # The blob first, then what points at it: there is no relationship between
    # these mappers for the unit of work to order them by.
    await session.flush()
    session.add(
        BlobSource(
            blob_id=blob_id,
            org_id=org_id,
            source_kind=SOURCE_KIND,
            source_id=str(note_id),
            chunk_index=0,
        )
    )
    for tag_id in await note_search.index_tag_ids(session, org_id=org_id, note_id=note_id):
        session.add(MemoryBlobTag(blob_id=blob_id, org_id=org_id, tag_id=tag_id))
    session.add(
        NoteTitleIndexPointer(note_id=note_id, org_id=org_id, blob_id=blob_id, content_hash=digest)
    )
    await session.flush()


async def _embedded(title: str) -> index_ahead.Embedded:
    from mycelium_core.services import note_search

    [chunk] = await note_search.embed_chunks([Chunk(text=title, index=0)])
    return index_ahead.Embedded(chunk.vector, chunk.model_id)


async def vector_ahead_of_index(session: AsyncSession, note: Note) -> index_ahead.Embedded | None:
    """The vector this transaction's commit will index the note's title under;
    None for a note with no title or that the index leaves out."""
    title = (note.title or "").strip()
    if not title or IndexScope(note.index_scope) == IndexScope.none:
        return None
    return await index_ahead.embed(session, title, _embedded)


# ---------------------------------------------------------------- backfill


class BackfillSweep(NamedTuple):
    """What one call examined. ``last`` is the cursor for the next call, None
    when nothing was left to examine."""

    indexed: int
    last: tuple[dt.datetime, uuid.UUID] | None


async def run_backfill(
    session: AsyncSession,
    *,
    batch_size: int = 1,
    after: tuple[dt.datetime, uuid.UUID] | None = None,
) -> BackfillSweep:
    """Index the titles that have no pointer yet: the ones written before
    migration 0135. The worker calls it a note per transaction
    (``note_search_backfill._drain``).

    The cursor moves on what was EXAMINED, in creation order, so a note whose
    resync fails is stepped over instead of being the only one every tick
    sees."""
    stmt = select(Note.created_at, Note.id).where(
        ~select(NoteTitleIndexPointer.note_id)
        .where(NoteTitleIndexPointer.note_id == Note.id)
        .exists(),
        Note.index_scope != IndexScope.none,
        Note.title.regexp_match(r"\S"),
    )
    if after is not None:
        stmt = stmt.where(
            tuple_(Note.created_at, Note.id) > tuple_(literal(after[0]), literal(after[1]))
        )
    rows = (await session.execute(stmt.order_by(Note.created_at, Note.id).limit(batch_size))).all()
    indexed = 0
    for _created_at, note_id in rows:
        try:
            async with session.begin_nested():
                await _resync(session, note_id)
            indexed += 1
        except Exception:
            logger.exception("note-title backfill failed for note_id=%s", note_id)
    last = (rows[-1][0], rows[-1][1]) if rows else None
    return BackfillSweep(indexed=indexed, last=last)
