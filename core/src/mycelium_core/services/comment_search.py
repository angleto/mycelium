"""Comment search: keep a comment's search blobs in sync with its text
(task 5b1d64f0, docs/adr/0120).

A comment on a task, or an annotation on a note part, is its own source in
the search index, so that a sentence of a work diary finds the task or the
note it was written on. The unified search resolves a comment hit to its
parent and gives it the parent's slot (``task_search.search_unified_with_meta``);
this module only keeps the blobs.

What a comment's blobs are
--------------------------
A set, one blob per chunk, chunked and embedded exactly as a note part
(``note_search.embed_chunks``, the same chunker and the same budget): a
work-diary entry can be as long as a part, and a single vector would cover
its head only. Provenance ``('comment', id)``; the pointer rows
(``comment_index_pointer``) name the parent.

The blobs inherit what decides where the parent is seen, so that a comment
is never visible where its parent is not:

- on a task: no project scalar, the task's tags and the ``task`` channel,
  as the task's own blob (``task_search``);
- on a note part: the note's project as the scalar, the note's tags and the
  ``note`` channel, as the part's blobs (``note_search``).

The parent's tag sync and rescope reach these blobs through the pointer
(``task_search.sync_task_blob_tags``, ``note_search.rescope_note_blobs`` and
``sync_note_blob_tags``). A parent at ``index_scope='none'`` has no comment
indexed.

Visibility is the search's, not the index's: a soft-deleted comment, or one
whose task or note is soft-deleted or held at the review gate, keeps its
blobs and is withheld by ``ineffective_source_blob_exclusion``, so a
restore needs no re-index. A hard delete erases the blobs by provenance:
``purge`` marks the comment, and the hard deletes of tasks and notes ask
:func:`sources_of_tasks` / :func:`sources_of_parts` before their rows go.

Mutation tracking
-----------------
Every write to a comment writes a revision (``annotations._log_annotation_revision``),
and that is where the comment is marked; mapper listeners cover the ORM
insert and delete. :func:`flush_comment_search_dirty` runs in
``db.tenant_session`` before commit, after the task and note indexes.

An edit rewrites the set rather than reconciling it slot by slot, as the
note indexer does. A comment is written once and seldom edited, so what the
reconcile protects (a blob's access counters and cluster across edits) is
worth less here than one write path; a hand tag on a comment blob does not
survive an edit of the comment.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import uuid
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from sqlalchemy import Select, delete, event, literal, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, object_session

from mycelium_core.embed_dims import EMBED_DIM
from mycelium_core.models.annotation import Annotation
from mycelium_core.models.comment_index_pointer import CommentIndexPointer
from mycelium_core.models.index_scope import IndexScope
from mycelium_core.models.memory_blob import BlobSource, MemoryBlob, MemoryBlobTag
from mycelium_core.models.note import Note
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.task import Task
from mycelium_core.services.chunker import pick_chunker
from mycelium_core.services.fts_language import detect_fts_language

logger = logging.getLogger(__name__)

SOURCE_KIND = "comment"

_DIRTY_KEY = "comment_search_dirty"
_DELETED_KEY = "comment_search_deleted"


# ---------------------------------------------------------------- marks


def _record_dirty(session: Session | None, comment_id: uuid.UUID | None) -> None:
    if session is None or comment_id is None:
        return
    session.info.setdefault(_DIRTY_KEY, set()).add(comment_id)


def _record_deleted(session: Session | None, comment_id: uuid.UUID | None) -> None:
    if session is None or comment_id is None:
        return
    session.info.setdefault(_DELETED_KEY, set()).add(comment_id)


def mark_comment_dirty(session: AsyncSession, comment_id: uuid.UUID) -> None:
    """Re-index the comment at commit. Called by every write to a comment,
    through the revision it writes; cheap and idempotent."""
    _record_dirty(session.sync_session, comment_id)


def mark_comment_deleted(session: AsyncSession, comment_id: uuid.UUID) -> None:
    """Erase the comment's blobs at commit. For the hard delete, which is a
    Core ``DELETE`` and fires no mapper event. The erase goes by provenance,
    which outlives the comment row, so it can run after the row is gone."""
    _record_deleted(session.sync_session, comment_id)


async def mark_comments_of_task_dirty(session: AsyncSession, *, task_id: uuid.UUID) -> None:
    """Re-index every comment of a task: its ``index_scope`` changed, and the
    scope lives on the task, which no comment listener sees."""
    ids = (
        await session.execute(select(Annotation.id).where(Annotation.task_id == task_id))
    ).scalars()
    for cid in ids:
        mark_comment_dirty(session, cid)


async def mark_comments_of_note_dirty(session: AsyncSession, *, note_id: uuid.UUID) -> None:
    """Re-index every annotation of a note: its ``index_scope`` changed, or
    one of its parts came from another note (a merge), which changes the
    note the annotation's blobs belong to."""
    ids = (
        await session.execute(
            select(Annotation.id)
            .join(NotePart, NotePart.id == Annotation.note_part_id)
            .where(NotePart.note_id == note_id)
        )
    ).scalars()
    for cid in ids:
        mark_comment_dirty(session, cid)


@event.listens_for(Annotation, "after_insert")
def _comment_after_insert(  # pyright: ignore[reportUnusedFunction]
    _mapper: object, _connection: object, target: Annotation
) -> None:
    _record_dirty(object_session(target), target.id)


@event.listens_for(Annotation, "after_update")
def _comment_after_update(  # pyright: ignore[reportUnusedFunction]
    _mapper: object, _connection: object, target: Annotation
) -> None:
    _record_dirty(object_session(target), target.id)


@event.listens_for(Annotation, "after_delete")
def _comment_after_delete(  # pyright: ignore[reportUnusedFunction]
    _mapper: object, _connection: object, target: Annotation
) -> None:
    _record_deleted(object_session(target), target.id)


# ---------------------------------------------------------------- rendering


def render_comment_for_search(comment: Annotation) -> str:
    """The comment's body, and for a suggestion the text it proposes: that
    is what a person remembers having written or read in it. The anchor
    quote is not included: it is the parent's text, already indexed there."""
    body = (comment.body or "").strip()
    proposed = (comment.proposed_text or "").strip() if comment.kind == "suggestion" else ""
    if body and proposed:
        return f"{body}\n\n{proposed}"
    return body or proposed


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- flush


def pending_sources(session: AsyncSession) -> list[tuple[str, str]]:
    """The provenance of what :func:`flush_comment_search_dirty` will write."""
    info = session.sync_session.info
    ids: set[uuid.UUID] = info.get(_DELETED_KEY, set()) | info.get(_DIRTY_KEY, set())
    return [(SOURCE_KIND, str(i)) for i in ids]


async def flush_comment_search_dirty(session: AsyncSession) -> None:
    """Process the marks accumulated in this transaction, before commit, in
    the window that runs without the caller's project perimeter (see
    ``db.index_maintenance_scope``): a comment blob of a project's note is
    written and erased whatever project the request is focused on. Same
    contract as the task and note flushes, including skipping a session a
    contained savepoint error left unusable."""
    from sqlalchemy.exc import InvalidRequestError

    info = session.sync_session.info
    deleted_ids: set[uuid.UUID] = info.pop(_DELETED_KEY, set())
    dirty_ids: set[uuid.UUID] = info.pop(_DIRTY_KEY, set())
    dirty_ids -= deleted_ids
    if not deleted_ids and not dirty_ids:
        return
    from mycelium_core.db import index_maintenance_scope

    try:
        async with index_maintenance_scope(session):
            if deleted_ids:
                await _erase(session, deleted_ids)
            for comment_id in dirty_ids:
                await _resync(session, comment_id)
    except InvalidRequestError as exc:
        logger.warning(
            "comment-search resync skipped (session unusable, likely partial "
            "savepoint rollback): %s",
            exc,
        )


# ---------------------------------------------------------------- hard delete


async def _erase(session: AsyncSession, comment_ids: Collection[uuid.UUID]) -> None:
    from mycelium_core.services.memory import erase_blobs_for_sources

    await erase_blobs_for_sources(session, sources=[(SOURCE_KIND, str(cid)) for cid in comment_ids])


async def sources_of_tasks(
    session: AsyncSession, task_ids: Sequence[uuid.UUID]
) -> list[tuple[str, str]]:
    """The provenance of every comment of these tasks, for a hard delete of
    the tasks to erase with its own: the comments go with the tasks by
    cascade, and once they are gone nothing names which blobs were theirs."""
    if not task_ids:
        return []
    ids = (
        await session.execute(select(Annotation.id).where(Annotation.task_id.in_(list(task_ids))))
    ).scalars()
    return [(SOURCE_KIND, str(cid)) for cid in ids]


async def with_replies(session: AsyncSession, comment_ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
    """These comments and every reply under them, held until the commit. A
    comment deleted for good takes its replies through a foreign key, which no
    listener of the index sees: whoever deletes one names them all. Held
    level by level, so a reply written meanwhile waits and then finds its
    parent gone."""
    found: set[uuid.UUID] = set()
    level = set(comment_ids)
    while level:
        await session.execute(
            select(Annotation.id)
            .where(Annotation.id.in_(level))
            .order_by(Annotation.id)
            .with_for_update()
        )
        found |= level
        replies = (
            await session.execute(select(Annotation.id).where(Annotation.parent_id.in_(level)))
        ).scalars()
        level = set(replies) - found
    return found


async def sources_of_parts(
    session: AsyncSession, part_ids: Sequence[uuid.UUID]
) -> list[tuple[str, str]]:
    """The provenance of every annotation of these note parts, for the same
    reason as :func:`sources_of_tasks`."""
    if not part_ids:
        return []
    ids = (
        await session.execute(
            select(Annotation.id).where(Annotation.note_part_id.in_(list(part_ids)))
        )
    ).scalars()
    return [(SOURCE_KIND, str(cid)) for cid in ids]


# ---------------------------------------------------------------- resync


@dataclass(frozen=True)
class _Parent:
    """What the comment's blobs inherit from where it was written."""

    task_id: uuid.UUID | None
    note_id: uuid.UUID | None
    part_id: uuid.UUID | None
    indexed: bool


async def _load(session: AsyncSession, comment_id: uuid.UUID) -> tuple[Annotation, _Parent] | None:
    """The comment, soft-deleted or not (visibility is decided at search
    time), with its parent and whether the parent is indexed at all."""
    comment = (
        await session.execute(select(Annotation).where(Annotation.id == comment_id))
    ).scalar_one_or_none()
    if comment is None:
        return None
    if comment.task_id is not None:
        scope = (
            await session.execute(select(Task.index_scope).where(Task.id == comment.task_id))
        ).scalar_one_or_none()
        return comment, _Parent(
            task_id=comment.task_id,
            note_id=None,
            part_id=None,
            indexed=scope is not None and IndexScope(scope) != IndexScope.none,
        )
    if comment.note_part_id is None:
        return None
    row = (
        await session.execute(
            select(NotePart.note_id, Note.index_scope)
            .join(Note, Note.id == NotePart.note_id)
            .where(NotePart.id == comment.note_part_id)
        )
    ).one_or_none()
    if row is None:
        return None
    note_id, scope = row
    return comment, _Parent(
        task_id=None,
        note_id=note_id,
        part_id=comment.note_part_id,
        indexed=IndexScope(scope) != IndexScope.none,
    )


async def _resync(session: AsyncSession, comment_id: uuid.UUID) -> None:
    """Bring the comment's set of blobs in line with its text and parent.

    - comment or parent gone, parent not indexed, nothing to index: erase
    - same text and same parent: nothing
    - otherwise: erase and write the set again
    """
    loaded = await _load(session, comment_id)
    if loaded is None:
        await _erase(session, [comment_id])
        return
    comment, parent = loaded
    text_body = render_comment_for_search(comment)
    if not parent.indexed or not text_body:
        await _erase(session, [comment_id])
        return
    new_hash = content_hash(text_body)
    # Columns, not the mapped row: the erase below is a Core DELETE that
    # cascades to the pointers in the database, and a pointer object left in
    # the identity map would collide with the one the rewrite adds under the
    # same key.
    head = (
        await session.execute(
            select(
                CommentIndexPointer.content_hash,
                CommentIndexPointer.task_id,
                CommentIndexPointer.note_id,
                CommentIndexPointer.part_id,
            )
            .where(CommentIndexPointer.comment_id == comment_id)
            .order_by(CommentIndexPointer.chunk_index)
            .limit(1)
        )
    ).one_or_none()
    if head is not None and tuple(head) == (
        new_hash,
        parent.task_id,
        parent.note_id,
        parent.part_id,
    ):
        return
    if head is not None:
        await _erase(session, [comment_id])
    await _write(session, comment=comment, parent=parent, text_body=text_body, digest=new_hash)


async def _write(
    session: AsyncSession,
    *,
    comment: Annotation,
    parent: _Parent,
    text_body: str,
    digest: str,
) -> None:
    from mycelium_core.services import note_search

    chunks = pick_chunker(namespace="note", text=text_body).chunks(text_body)
    embedded = await note_search.embed_chunks(chunks)
    if parent.task_id is not None:
        project_id = None
        namespace = "task"
        tag_ids = await _task_index_tag_ids(session, org_id=comment.org_id, task_id=parent.task_id)
    elif parent.note_id is not None:
        project_id = await note_search.project_of_note(session, note_id=parent.note_id)
        namespace = "note"
        tag_ids = await note_search.index_tag_ids(
            session, org_id=comment.org_id, note_id=parent.note_id
        )
    else:
        # ``_load`` builds a parent with one of the two, and the CHECK on the
        # pointer table refuses a row with neither.
        raise ValueError(f"comment {comment.id} has no parent to index under")

    now = dt.datetime.now(tz=dt.UTC)
    blob_ids: dict[int, uuid.UUID] = {}
    for chunk in embedded:
        blob_ids[chunk.index] = (blob_id := uuid.uuid4())
        session.add(
            MemoryBlob(
                id=blob_id,
                org_id=comment.org_id,
                project_id=project_id,
                namespace=namespace,
                tier="hot",
                text=chunk.text,
                fts_language=detect_fts_language(chunk.text),
                embedding=chunk.vector,
                model_id=chunk.model_id,
                dim=EMBED_DIM,
                access_count=1,
                last_accessed_at=now,
            )
        )
    # Blobs first, then what points at them: there is no relationship
    # between these mappers for the unit of work to order them by (the
    # reason ``note_search._write_chunk_blobs`` flushes twice).
    await session.flush()
    for index, blob_id in blob_ids.items():
        session.add(
            BlobSource(
                blob_id=blob_id,
                org_id=comment.org_id,
                source_kind=SOURCE_KIND,
                source_id=str(comment.id),
                chunk_index=index,
            )
        )
        for tid in tag_ids:
            session.add(MemoryBlobTag(blob_id=blob_id, org_id=comment.org_id, tag_id=tid))
    await session.flush()
    pointers = [
        CommentIndexPointer(
            comment_id=comment.id,
            chunk_index=index,
            org_id=comment.org_id,
            blob_id=blob_id,
            task_id=parent.task_id,
            note_id=parent.note_id,
            part_id=parent.part_id,
            content_hash=digest,
        )
        for index, blob_id in sorted(blob_ids.items())
    ]
    try:
        async with session.begin_nested():
            session.add_all(pointers)
            await session.flush()
    except IntegrityError:
        # A concurrent resync wrote the set first; its blobs are canonical.
        await session.execute(
            delete(MemoryBlob).where(
                MemoryBlob.id.in_(list(blob_ids.values())),
                MemoryBlob.org_id == comment.org_id,
            )
        )


async def _task_index_tag_ids(
    session: AsyncSession, *, org_id: uuid.UUID, task_id: uuid.UUID
) -> list[uuid.UUID]:
    """The tags a task comment's blobs carry: the task's, and the ``task``
    channel, which is what the task search queries. The same set the task's
    own blob gets (``task_search._attach_inherited_tags`` and
    ``_attach_channel_tag``)."""
    from mycelium_core.models.tag import Tag, TagKind
    from mycelium_core.models.task_tag import TaskTag
    from mycelium_core.services import taxonomy

    out = list(
        dict.fromkeys(
            (await session.execute(select(TaskTag.tag_id).where(TaskTag.task_id == task_id)))
            .scalars()
            .all()
        )
    )
    await taxonomy.ensure_default_memory_channels(session, org_id=org_id)
    channel_id = (
        await session.execute(
            select(Tag.id).where(Tag.kind == TagKind.memory_channel, Tag.system_key == "task")
        )
    ).scalar_one_or_none()
    if channel_id is not None and channel_id not in out:
        out.append(channel_id)
    return out


# ---------------------------------------------------------------- the parent's maintenance


def blobs_of_tasks(
    task_ids: Sequence[uuid.UUID] | Select[tuple[uuid.UUID]],
) -> Select[tuple[uuid.UUID]]:
    """The comment blobs of these tasks, for the task's tag sync."""
    return select(CommentIndexPointer.blob_id).where(CommentIndexPointer.task_id.in_(task_ids))


def blobs_of_notes(
    note_ids: Sequence[uuid.UUID] | Select[tuple[uuid.UUID]],
) -> Select[tuple[uuid.UUID]]:
    """The annotation blobs of these notes, for the note's rescope and tag
    sync."""
    return select(CommentIndexPointer.blob_id).where(CommentIndexPointer.note_id.in_(note_ids))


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
    """Index comments that have no pointer yet: the ones written before this
    index existed (migration 0092). The worker calls it a comment per
    transaction (``note_search_backfill._drain``).

    Skips those whose parent is not indexed, which have no pointer by
    design. The cursor moves on what was EXAMINED, in creation order, so a
    comment that renders empty or whose resync fails is stepped over instead
    of being the only comment every tick sees."""
    has_pointer = (
        select(CommentIndexPointer.comment_id)
        .where(CommentIndexPointer.comment_id == Annotation.id)
        .exists()
    )
    task_indexed = (
        select(Task.id)
        .where(Task.id == Annotation.task_id, Task.index_scope != IndexScope.none)
        .exists()
    )
    note_indexed = (
        select(NotePart.id)
        .join(Note, Note.id == NotePart.note_id)
        .where(NotePart.id == Annotation.note_part_id, Note.index_scope != IndexScope.none)
        .exists()
    )
    stmt = select(Annotation.created_at, Annotation.id).where(
        ~has_pointer, task_indexed | note_indexed
    )
    if after is not None:
        stmt = stmt.where(
            tuple_(Annotation.created_at, Annotation.id)
            > tuple_(literal(after[0]), literal(after[1]))
        )
    rows = (
        await session.execute(stmt.order_by(Annotation.created_at, Annotation.id).limit(batch_size))
    ).all()
    indexed = 0
    for _created_at, comment_id in rows:
        try:
            async with session.begin_nested():
                await _resync(session, comment_id)
            indexed += 1
        except Exception:
            logger.exception("comment-search backfill failed for comment_id=%s", comment_id)
    last = (rows[-1][0], rows[-1][1]) if rows else None
    return BackfillSweep(indexed=indexed, last=last)
