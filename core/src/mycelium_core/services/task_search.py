"""Task search: keep one memory blob per task in sync with task content.

Tasks become first-class hits in the existing memory pipeline
(``memory_blobs``: FTS generated + pgvector + RRF) without a parallel
index. The binding is 1:1 via ``task_index_pointer``; the blob text is
``title || description || checklist joined`` (one blob per task --
checklist is NOT indexed per-item: a match brings you to the task, the
item is UX).

Mutation tracking
-----------------
Sync SQLAlchemy event listeners on ``Task`` and ``TaskChecklistItem``
(after_insert / after_update / after_delete) push the touched task ids
into ``session.info``. The async helper :func:`flush_task_search_dirty`
drains that set and UPSERTs the blob; it is called from ``db.tenant_session``
just before commit, so every mutation path that opens a tenant session
gets the resync for free (no per-service hook).

Why a separate async flush
~~~~~~~~~~~~~~~~~~~~~~~~~~
SQLAlchemy event listeners on the sync ``Session`` cannot ``await``;
the live connection here is asyncpg, so the resync (embedder call +
ORM I/O) must run on the async path. The listener does the cheap
"remember the id" step, the async flush does the I/O. The net effect
matches the design intent: declarative tracking (fires from every code
path), single async chokepoint, no bus factor in business services.

content_hash
------------
Stored on the pointer. INSERT path: write blob + pointer. UPDATE path:
recompute over the rendered text; unchanged -> skip (state/priority/due
mutations don't touch ``text``, so they cost zero embed). Changed ->
update blob text + re-embed, update pointer hash. The FTS generated
column updates automatically with ``text``.

Embedder timeout
----------------
2 s wrap on the embedder call. On timeout/exception the blob is stored
keyword-only (model_id='none', embedding=NULL); FTS still covers the
text and :func:`run_embedding_backfill` re-embeds it later off the
write path. Race protection in the worker uses the pointer's
``content_hash`` -- if the task was re-resynced between read and
write, the worker skips the stale row.

Project scoping
---------------
Task blobs are stored with ``project_id=NULL`` and live in the org-wide
search surface. ``memory.retrieve`` narrows note blobs to the project a
caller names; the unified ``/search`` endpoint runs a separate retrieve
with ``project_id=None`` for ``kind=task`` so task hits are not filtered
out by an active project context. Project filtering on task search is
exposed via the project tag id (faceted, not by column).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal

from sqlalchemy import (
    ColumnElement,
    Select,
    String,
    and_,
    case,
    cast,
    delete,
    event,
    func,
    or_,
    select,
    tuple_,
    union,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, object_session

from mycelium_core.embed_dims import EMBED_DIM
from mycelium_core.embedder import Embedder, EmbedResult, EmbedSide, get_embedder
from mycelium_core.errors import DomainError
from mycelium_core.models.comment_index_pointer import CommentIndexPointer
from mycelium_core.models.identity import Identity
from mycelium_core.models.index_scope import IndexScope
from mycelium_core.models.memory_blob import BlobSource, MemoryBlob
from mycelium_core.models.note import Note
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.note_part_index_pointer import NotePartIndexPointer
from mycelium_core.models.note_title_index_pointer import NoteTitleIndexPointer
from mycelium_core.models.task import Task
from mycelium_core.models.task_checklist_item import TaskChecklistItem
from mycelium_core.models.task_index_pointer import TaskIndexPointer
from mycelium_core.services import body_references, comment_search, index_ahead
from mycelium_core.services.blob_locks import lock_blobs_for_tagging
from mycelium_core.services.fts_language import detect_fts_language
from mycelium_core.services.note_effective import note_is_effective
from mycelium_core.services.retrieval.stages.rerank import combine_outcomes

if TYPE_CHECKING:
    # Imported under TYPE_CHECKING only: ``memory`` is otherwise imported at
    # call time (see the note in search_unified) to keep the import graph
    # acyclic. At runtime the value is built via ``memory_svc.RetrievalMeta``.
    from mycelium_core.services.memory import RetrievalMeta

logger = logging.getLogger(__name__)

_DIRTY_KEY = "task_search_dirty"
_DELETED_KEY = "task_search_deleted"
_EMBED_TIMEOUT_S = 2.0
# Rank-fusion constant for the unified merge. The branches are fused by the
# RANK a hit holds inside its OWN branch, not by its absolute score, because
# the scores are not comparable across branches and the arithmetic says so:
# a hit accumulates one RRF term per stage that ranked it, and
# ``lexical_exact`` is weighted 1.0 against 0.2 for stem and semantic. A note
# quoting one word of the query therefore scores 0.0227 (exact + stem +
# semantic) while a task that is rank 1 in its own branch on stem+semantic
# scores 0.0066 -- three and a half times less, for being a different kind of
# document rather than a worse answer.
#
# This replaced a cross-branch relative floor (keep hits within 0.4 of the
# top score, 2026-09-06) whose comment claimed "the branches share one RRF
# scale, so their scores are directly comparable". They share the formula,
# not the scale. The consequence was measured on the frozen gold set on
# 2026-09-12: asking for notes AND tasks together returned ZERO task hits on
# all twenty questions, recall@5 0/20 against a 3/20 baseline, while the task
# branch alone answered three of them at position 1. One corpus was
# silencing the other.
#
# k=60 is RRF's usual constant and the one the per-branch fusion already
# uses. Ties inside a rank tier are broken by the raw score, so quality still
# orders what rank has made equal.
_MERGE_RRF_K = 60
_NO_EMBED_MODEL = "none"


# ---------------------------------------------------------------- listeners


def _record_dirty(session: Session | None, task_id: uuid.UUID | None) -> None:
    if session is None or task_id is None:
        return
    session.info.setdefault(_DIRTY_KEY, set()).add(task_id)
    # The written-reference projection (ADR-0073) reads the description from
    # the same marks; its own digest skips a task whose description did not
    # change.
    body_references.record_task(session, task_id)


def _record_deleted(session: Session | None, task_id: uuid.UUID | None) -> None:
    if session is None or task_id is None:
        return
    session.info.setdefault(_DELETED_KEY, set()).add(task_id)


def mark_task_dirty(session: AsyncSession, task_id: uuid.UUID) -> None:
    """Mark a task for re-index at commit time.

    The mapper listeners below cover the ORM path (``session.add(task)``
    in ``create_task``, ``session.delete(item)`` for checklist items),
    but ``optimistic_update`` / Core ``update``/``delete`` go via the
    Core API and bypass mapper-level events entirely (the SQLAlchemy
    docs note this explicitly: mapper events fire only for the unit-of-
    work flush). The few choke points in ``services.tasks`` and
    ``services.task_checklist`` that issue Core-level mutations call
    this helper so the resync still fires on commit.

    Cheap and idempotent: dedup via a ``set``; nothing is sent to the DB
    here (the actual blob upsert happens in
    :func:`flush_task_search_dirty`).
    """
    _record_dirty(session.sync_session, task_id)


# The decorator side-effects are what matters here; the function names
# are deliberately unused references (pyright can't see the registration).


@event.listens_for(Task, "after_insert")
def _task_after_insert(  # pyright: ignore[reportUnusedFunction]
    _mapper: object, _connection: object, target: Task
) -> None:
    _record_dirty(object_session(target), target.id)


@event.listens_for(Task, "after_update")
def _task_after_update(  # pyright: ignore[reportUnusedFunction]
    _mapper: object, _connection: object, target: Task
) -> None:
    # Skip mutations that don't change the searchable text. ``text`` here
    # is the rendered (title + description + items) blob; a state /
    # priority / due-date update leaves it unchanged and the resync will
    # short-circuit on the content_hash. We still enqueue here -- the
    # cheap hash compare in the flush is the right place to decide.
    _record_dirty(object_session(target), target.id)


@event.listens_for(Task, "after_delete")
def _task_after_delete(  # pyright: ignore[reportUnusedFunction]
    _mapper: object, _connection: object, target: Task
) -> None:
    _record_deleted(object_session(target), target.id)


@event.listens_for(TaskChecklistItem, "after_insert")
def _item_after_insert(  # pyright: ignore[reportUnusedFunction]
    _mapper: object, _connection: object, target: TaskChecklistItem
) -> None:
    _record_dirty(object_session(target), target.task_id)


@event.listens_for(TaskChecklistItem, "after_update")
def _item_after_update(  # pyright: ignore[reportUnusedFunction]
    _mapper: object, _connection: object, target: TaskChecklistItem
) -> None:
    _record_dirty(object_session(target), target.task_id)


@event.listens_for(TaskChecklistItem, "after_delete")
def _item_after_delete(  # pyright: ignore[reportUnusedFunction]
    _mapper: object, _connection: object, target: TaskChecklistItem
) -> None:
    _record_dirty(object_session(target), target.task_id)


# ---------------------------------------------------------------- rendering


def render_task_for_search(task: Task, items: list[TaskChecklistItem]) -> str:
    """Bullet-markdown rendering, no bracket noise (cleaner for the
    multilingual e5 encoder). Items are ordered by position asc + id
    for determinism. Done items are struck through so the model still
    sees the token but with a contextual marker."""
    parts: list[str] = [task.title or ""]
    if task.description:
        parts.append("")
        parts.append(task.description)
    if items:
        ordered = sorted(items, key=lambda i: (i.position, str(i.id)))
        parts.append("")
        for it in ordered:
            label = it.text or ""
            parts.append(f"- ~~{label}~~" if it.done else f"- {label}")
    return "\n".join(parts).strip()


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- embedder helper


@dataclass
class _TimeoutEmbedder:
    """Wrap an Embedder so a slow encode degrades to keyword-only rather
    than blocking commit. The downstream ``memory.write_blob`` already
    swallows arbitrary embed failures (keyword-only fallback), so we
    just need to ensure the call returns in bounded time."""

    inner: Embedder
    timeout: float

    async def embed(self, text: str, *, side: EmbedSide) -> EmbedResult:
        return await asyncio.wait_for(self.inner.embed(text, side=side), timeout=self.timeout)


# ---------------------------------------------------------------- flush


def pending_sources(session: AsyncSession) -> list[tuple[str, str]]:
    """The provenance of what :func:`flush_task_search_dirty` will write."""
    info = session.sync_session.info
    ids: set[uuid.UUID] = info.get(_DELETED_KEY, set()) | info.get(_DIRTY_KEY, set())
    return [("task", str(i)) for i in ids]


async def flush_task_search_dirty(session: AsyncSession) -> None:
    """Process the dirty/deleted sets accumulated by the listeners.

    Called by ``db.tenant_session`` right before commit, so the resync
    is in the same transaction as the task mutation (FTS becomes
    visible atomically with the write; semantic vector best-effort
    inside the 2s timeout, recovered async otherwise).

    Idempotent: an empty session does nothing. Re-entry safe: pops the
    sets so a nested helper doesn't re-process the same ids.

    Robust to a partially-rolled-back outer transaction: if a caller
    swallowed an IntegrityError raised through a nested SAVEPOINT
    (``services.tasks.create_task`` does this for the appointment-
    overlap path) the AsyncSession may be in a state where its outer
    transactional context is marked as closed, and a fresh execute
    raises ``InvalidRequestError``. We then skip the resync entirely:
    the embedding backfill worker will reconcile the index at its
    next tick (the listener-driven path is authoritative when the
    transaction is healthy; this is the same "keyword-only now,
    semantic later" tradeoff as the embed timeout path).
    """
    from sqlalchemy.exc import InvalidRequestError

    info = session.sync_session.info
    deleted_ids: set[uuid.UUID] = info.pop(_DELETED_KEY, set())
    dirty_ids: set[uuid.UUID] = info.pop(_DIRTY_KEY, set())
    # A task that is being deleted shouldn't also be re-indexed.
    dirty_ids -= deleted_ids
    if not deleted_ids and not dirty_ids:
        return
    from mycelium_core.db import index_maintenance_scope

    try:
        # The blobs this maintains are org-scoped by construction, so the
        # request's project perimeter must not filter them: see
        # ``db.index_maintenance_scope``. Inside the ``try`` and after the
        # early return above, so a caller that reaches the flush with an
        # aborted transaction and nothing pending still emits no SQL.
        async with index_maintenance_scope(session):
            for task_id in deleted_ids:
                await _delete_task_blob(session, task_id)
            for task_id in dirty_ids:
                await _resync_task_blob(session, task_id)
    except InvalidRequestError as exc:
        logger.warning(
            "task-search resync skipped (session unusable, likely partial savepoint rollback): %s",
            exc,
        )


# ---------------------------------------------------------------- delete


async def _delete_task_blob(session: AsyncSession, task_id: uuid.UUID) -> None:
    """Remove the blob owned by this task (pointer cascades).

    The task row may already be gone (after_delete fires post-flush),
    so this is org-blind here on purpose: the pointer carries ``org_id``
    and RLS scopes the SELECT to the current tenant; an attempted
    cross-org delete would simply find no row.
    """
    row = (
        await session.execute(
            select(TaskIndexPointer.blob_id, TaskIndexPointer.org_id).where(
                TaskIndexPointer.task_id == task_id
            )
        )
    ).one_or_none()
    if row is None:
        return
    blob_id, org_id = row
    # Deleting the blob cascades to ``blob_sources``, ``memory_blob_tags``
    # and the pointer itself (FK ON DELETE CASCADE on both legs).
    await session.execute(
        delete(MemoryBlob).where(MemoryBlob.id == blob_id, MemoryBlob.org_id == org_id)
    )


# ---------------------------------------------------------------- resync


async def _load_task_with_items(
    session: AsyncSession, task_id: uuid.UUID
) -> tuple[Task, list[TaskChecklistItem]] | None:
    """Load the live task row + its items.

    Soft-deleted and archived tasks ARE returned: the blob stays in
    place so the unified ``/search`` endpoint can opt-in to surface them
    via ``include_deleted`` / ``include_archived`` (the visibility
    filter is applied at search time, not at index time). Only a hard
    row-removal (which the mapper ``after_delete`` listener catches)
    drops the blob.
    """
    task = (await session.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
    if task is None:
        return None
    items = list(
        (
            await session.execute(
                select(TaskChecklistItem).where(TaskChecklistItem.task_id == task_id)
            )
        )
        .scalars()
        .all()
    )
    return task, items


async def _resync_task_blob(session: AsyncSession, task_id: uuid.UUID) -> None:
    """UPSERT one blob for the task + maintain the pointer.

    Three paths, gated on (a) pointer existence and (b) content hash:
      - no pointer: INSERT blob (channel='task', source=task) + pointer
      - pointer + same hash: skip (cheap path, no embed)
      - pointer + new hash: UPDATE blob text+embedding, UPDATE hash
    """
    loaded = await _load_task_with_items(session, task_id)
    if loaded is None:
        # Task is gone (soft-delete or hard-delete that didn't go through
        # after_delete -- e.g. a bulk SQL DELETE). Clean the pointer too,
        # otherwise we'd hold a blob with no source-of-truth.
        await _delete_task_blob(session, task_id)
        return
    task, items = loaded
    if task.index_scope == IndexScope.none:
        # Before the content_hash short-circuit below, deliberately. A scope
        # flip does not change the rendered text, so the hash is unchanged and
        # a guard placed after the short-circuit would never run on a row that
        # is already indexed -- which is the whole remedy case. Delete rather
        # than skip, or the stale blob stays retrievable for good. The blob of
        # a task is 1:1 by construction (no chunker on this path), so the
        # pointer resolves the whole set.
        await _delete_task_blob(session, task_id)
        return
    text_body = render_task_for_search(task, items)
    new_hash = content_hash(text_body)

    pointer = (
        await session.execute(select(TaskIndexPointer).where(TaskIndexPointer.task_id == task_id))
    ).scalar_one_or_none()

    if pointer is not None and pointer.content_hash == new_hash:
        return

    vector, model_id = index_ahead.take(session, text_body) or await _embedded(text_body)

    if pointer is None:
        await _create_blob_and_pointer(
            session=session,
            task=task,
            text_body=text_body,
            content_hash_value=new_hash,
            vector=vector,
            model_id=model_id,
        )
    else:
        await _update_blob_and_pointer(
            session=session,
            pointer=pointer,
            text_body=text_body,
            content_hash_value=new_hash,
            vector=vector,
            model_id=model_id,
        )


async def _embedded(text_body: str) -> index_ahead.Embedded:
    embedder = _TimeoutEmbedder(get_embedder(), _EMBED_TIMEOUT_S)
    vector, model_id, _tokens = await _safe_embed(embedder, text_body)
    return index_ahead.Embedded(vector, model_id)


async def vector_ahead_of_index(
    session: AsyncSession, task_id: uuid.UUID
) -> index_ahead.Embedded | None:
    """The vector this transaction's commit will index the task under; None
    for a task that is gone or that the index leaves out."""
    loaded = await _load_task_with_items(session, task_id)
    if loaded is None or loaded[0].index_scope == IndexScope.none:
        return None
    return await index_ahead.embed(session, render_task_for_search(*loaded), _embedded)


async def _safe_embed(
    embedder: _TimeoutEmbedder, text_body: str
) -> tuple[list[float] | None, str, int]:
    """Best-effort embed. On timeout or any embedder failure (missing
    optional extra, model load error, dim mismatch raised upstream),
    return a keyword-only result; the FTS branch will still cover this
    blob and :func:`run_embedding_backfill` retries later."""
    try:
        result = await embedder.embed(text_body, side=EmbedSide.document)
    except TimeoutError:
        # 2 s wall-clock cap was hit; storing keyword-only is the design
        # contract here, the backfill worker recovers the vector later.
        return None, _NO_EMBED_MODEL, 0
    except Exception as exc:
        logger.debug("task-search embed failed: %s", exc)
        return None, _NO_EMBED_MODEL, 0
    if not result.vector or len(result.vector) != EMBED_DIM:
        return None, _NO_EMBED_MODEL, 0
    return list(result.vector), result.model_id, result.tokens


async def _create_blob_and_pointer(
    *,
    session: AsyncSession,
    task: Task,
    text_body: str,
    content_hash_value: str,
    vector: list[float] | None,
    model_id: str,
) -> None:
    """Insert path. The blob carries channel_key='task' via the
    ``memory_channel`` tag attached below; ``project_id`` stays NULL
    so the task hit is org-wide (see module docstring 'Project
    scoping')."""
    dt.datetime.now(tz=dt.UTC)
    blob = MemoryBlob(
        org_id=task.org_id,
        project_id=None,
        namespace="task",
        text=text_body,
        fts_language=detect_fts_language(text_body),
        embedding=vector,
        model_id=model_id,
        dim=EMBED_DIM,
    )
    session.add(blob)
    await session.flush()
    session.add(
        BlobSource(
            blob_id=blob.id,
            org_id=task.org_id,
            source_kind="task",
            source_id=str(task.id),
        )
    )
    await _attach_inherited_tags(session, org_id=task.org_id, blob_id=blob.id, task_id=task.id)
    await _attach_channel_tag(session, org_id=task.org_id, blob_id=blob.id)
    try:
        async with session.begin_nested():
            session.add(
                TaskIndexPointer(
                    task_id=task.id,
                    org_id=task.org_id,
                    blob_id=blob.id,
                    content_hash=content_hash_value,
                )
            )
            await session.flush()
    except IntegrityError:
        # Concurrent resync just inserted the pointer. Drop the blob we
        # just made: the other transaction's blob is the canonical one,
        # ours would be orphaned (UNIQUE(blob_id) already protects the
        # winner). The duplicate blob is cleaned up here so the row
        # count stays correct.
        await session.execute(
            delete(MemoryBlob).where(MemoryBlob.id == blob.id, MemoryBlob.org_id == task.org_id)
        )


async def _update_blob_and_pointer(
    *,
    session: AsyncSession,
    pointer: TaskIndexPointer,
    text_body: str,
    content_hash_value: str,
    vector: list[float] | None,
    model_id: str,
) -> None:
    """Update path. Direct SQL UPDATE on the blob (preserves
    cluster/access counters); FTS is a generated column over ``text``
    so it follows automatically."""
    await session.execute(
        update(MemoryBlob)
        .where(MemoryBlob.id == pointer.blob_id, MemoryBlob.org_id == pointer.org_id)
        .values(
            text=text_body,
            fts_language=detect_fts_language(text_body),
            embedding=vector,
            model_id=model_id,
            dim=EMBED_DIM,
        )
    )
    pointer.content_hash = content_hash_value


# ---------------------------------------------------------------- tag wiring


async def _attach_inherited_tags(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    blob_id: uuid.UUID,
    task_id: uuid.UUID,
) -> None:
    """Copy the task's tags onto its blob (same spirit as
    ``memory._inherited_tag_ids``, but here we know the single source
    so we don't go through the generic helper)."""
    from mycelium_core.models.memory_blob import MemoryBlobTag
    from mycelium_core.models.task_tag import TaskTag

    rows = (
        (await session.execute(select(TaskTag.tag_id).where(TaskTag.task_id == task_id)))
        .scalars()
        .all()
    )
    for tid in set(rows):
        session.add(MemoryBlobTag(blob_id=blob_id, org_id=org_id, tag_id=tid))
    if rows:
        await session.flush()


# A source id of kind ``task`` is ``str(task.id)`` when a service wrote it,
# but ``memory_write`` takes its sources from the caller: the guard keeps a
# malformed one from failing the cast. Migration 0081 spells the same guard.
_UUID_TEXT = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


def _task_of_source(source_id: ColumnElement[str]) -> ColumnElement[uuid.UUID | None]:
    return case(
        (source_id.regexp_match(_UUID_TEXT), cast(source_id, PG_UUID(as_uuid=True))),
        else_=None,
    )


def _derived_from(
    task_ids: Sequence[uuid.UUID] | Select[tuple[uuid.UUID]],
) -> Select[tuple[uuid.UUID]]:
    """The blobs derived from these tasks: they name one as a source and are
    not the index blob of a task or of a note part, which follow their own
    source. ``memory.write_blob(sources=[("task", id)])`` copies the task's
    tags onto them (the agent runtime's memory, an assistant's
    ``memory_write``)."""
    as_text = select(cast(Task.id, String)).where(Task.id.in_(task_ids))
    return select(BlobSource.blob_id).where(
        BlobSource.source_kind == "task",
        BlobSource.source_id.in_(as_text),
        ~select(TaskIndexPointer.blob_id)
        .where(TaskIndexPointer.blob_id == BlobSource.blob_id)
        .exists(),
        ~select(NotePartIndexPointer.blob_id)
        .where(NotePartIndexPointer.blob_id == BlobSource.blob_id)
        .exists(),
    )


async def sync_task_blob_tags(
    session: AsyncSession, *, task_ids: Sequence[uuid.UUID] | Select[tuple[uuid.UUID]]
) -> None:
    """Bring the blobs of each task back in line with the task's tags: its
    own index blob, and the blobs derived from it.

    ``task_ids`` is a sequence of ids or a scalar subquery of them, so a bulk
    re-tag (``tag_assignment.rebind_project_client``) stays one statement.

    The index blob copies the task's tags once, when it is created
    (:func:`_attach_inherited_tags`), and the resync never revisits them: a
    tag change leaves the rendered text alone, so the content hash matches and
    :func:`_resync_task_blob` returns before it reaches the blob. A task moved
    from one project to another therefore kept the old project's tag on its
    blob (observed failing on 2.6 at 8d8d3452 by
    ``test_a_task_moved_to_another_project_leaves_the_old_one``). Under the
    membership filter of ADR-0114 the tag decides which project a task blob is
    in, so it has to follow the task. Called from every writer of
    ``task_tags``, all of which live in ``tag_assignment``.

    Two rules, because a blob's tags are of two kinds. A STRUCTURAL tag (the
    task's client and project, ``STRUCTURAL_TAG_KINDS``) is exact: one the
    task no longer carries is removed, since the project tag is where the
    blob lives. Every other tag is a facet, and facets are only added: a blob
    tag may have been attached by hand (``memory.attach_blob_tag``, a curation
    door open to a person and to an assistant), the row does not record
    whether it was inherited or curated, and a resync that made the set equal
    the task's would delete by hand what was added by hand. That is the rule
    the note indexer already follows (``note_search.add_missing_blob_tags``),
    and its cost is the same: a facet detached from the task stays on the
    blob. The ``memory_channel`` tag is a facet and so is kept. Blobs not yet
    created have no pointer and are left to the creation path, which reads
    the tags as they are at commit.

    A blob DERIVED from tasks follows them the same way, structural tags
    only (it was written by somebody, and its facets are theirs): it takes
    the client tags of its source tasks, and their project tag when they
    agree on one and the blob has no scalar of its own. When its sources
    name two projects, which ``write_blob`` refuses but a later move of one
    source can produce, it names no project tag: the move is not refused for
    a blob it did not write, and the blob does not stay in a project its
    source left (``test_a_blob_derived_from_a_task_follows_it_to_another_project``,
    observed failing before this). A scalar set by the writer is left alone
    and decides, as everywhere. Migration 0081 applied this rule once to the
    blobs written before it.

    Every blob touched is locked first (``blob_locks``), so a hand tag being
    written on it at the same time is either seen and removed here, or sees
    this and is refused.
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from mycelium_core.models.memory_blob import MemoryBlobTag
    from mycelium_core.models.tag import STRUCTURAL_TAG_KINDS, Tag, TagKind
    from mycelium_core.models.task_tag import TaskTag

    # The task's index blob and its comments' blobs (docs/adr/0120): a
    # comment is seen where its task is, so its blobs carry the task's tags
    # and follow them the same way.
    own_blobs = select(TaskIndexPointer.blob_id).where(TaskIndexPointer.task_id.in_(task_ids))
    pointers = union(own_blobs, comment_search.blobs_of_tasks(task_ids))
    derived = _derived_from(task_ids)
    await lock_blobs_for_tagging(
        session, union(own_blobs, comment_search.blobs_of_tasks(task_ids), derived)
    )

    blob_task = union_all(
        select(TaskIndexPointer.blob_id, TaskIndexPointer.org_id, TaskIndexPointer.task_id),
        select(
            CommentIndexPointer.blob_id, CommentIndexPointer.org_id, CommentIndexPointer.task_id
        ).where(CommentIndexPointer.task_id.is_not(None)),
    ).subquery("blob_task")
    owned_by_task = (
        select(TaskTag.tag_id)
        .join(blob_task, blob_task.c.task_id == TaskTag.task_id)
        .where(blob_task.c.blob_id == MemoryBlobTag.blob_id)
    )
    structural = select(Tag.id).where(Tag.kind.in_(STRUCTURAL_TAG_KINDS))
    await session.execute(
        delete(MemoryBlobTag).where(
            MemoryBlobTag.blob_id.in_(pointers),
            MemoryBlobTag.tag_id.in_(structural),
            MemoryBlobTag.tag_id.not_in(owned_by_task),
        )
    )
    await session.execute(
        pg_insert(MemoryBlobTag)
        .from_select(
            ["blob_id", "org_id", "tag_id"],
            select(blob_task.c.blob_id, blob_task.c.org_id, TaskTag.tag_id)
            .join(TaskTag, TaskTag.task_id == blob_task.c.task_id)
            .where(blob_task.c.task_id.in_(task_ids)),
        )
        .on_conflict_do_nothing()
    )

    # Derived blobs: what ALL their task sources give them, not only the
    # tasks that moved.
    sources = BlobSource.__table__.alias("src")
    owned_rows = (
        select(sources.c.blob_id, sources.c.org_id, TaskTag.tag_id, Tag.kind)
        .join(TaskTag, TaskTag.task_id == _task_of_source(sources.c.source_id))
        .join(Tag, Tag.id == TaskTag.tag_id)
        .where(
            sources.c.source_kind == "task",
            sources.c.blob_id.in_(derived),
            Tag.kind.in_(STRUCTURAL_TAG_KINDS),
        )
        .cte("owned")
    )
    others = owned_rows.alias("o2")
    projects_named = (
        select(func.count(func.distinct(others.c.tag_id)))
        .where(others.c.blob_id == MemoryBlob.id, others.c.kind == TagKind.project)
        .correlate(MemoryBlob)
        .scalar_subquery()
    )
    desired = (
        select(owned_rows.c.blob_id, owned_rows.c.org_id, owned_rows.c.tag_id)
        .join(
            MemoryBlob,
            and_(MemoryBlob.id == owned_rows.c.blob_id, MemoryBlob.org_id == owned_rows.c.org_id),
        )
        .where(
            or_(
                owned_rows.c.kind == TagKind.client,
                and_(MemoryBlob.project_id.is_(None), projects_named == 1),
            )
        )
        .distinct()
    )
    desired_cte = desired.cte("desired")
    blob_scalar = (
        select(MemoryBlob.project_id)
        .where(MemoryBlob.id == MemoryBlobTag.blob_id, MemoryBlob.org_id == MemoryBlobTag.org_id)
        .correlate(MemoryBlobTag)
        .scalar_subquery()
    )
    await session.execute(
        delete(MemoryBlobTag)
        .where(
            MemoryBlobTag.blob_id.in_(derived),
            MemoryBlobTag.tag_id.in_(structural),
            # A writer's scalar decides; the database keeps its tag agreeing.
            ~and_(MemoryBlobTag.tag_kind == TagKind.project, blob_scalar.is_not(None)),
            tuple_(MemoryBlobTag.blob_id, MemoryBlobTag.tag_id).not_in(
                select(desired_cte.c.blob_id, desired_cte.c.tag_id)
            ),
        )
        .add_cte(desired_cte)
    )
    await session.execute(
        pg_insert(MemoryBlobTag)
        .from_select(["blob_id", "org_id", "tag_id"], desired)
        .on_conflict_do_nothing()
    )


async def _attach_channel_tag(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    blob_id: uuid.UUID,
) -> None:
    """Pin the blob to the ``memory_channel`` tag with system_key='task'.
    Seeded lazily by ``taxonomy.ensure_default_memory_channels`` for
    every tenant; we ensure-seed here to keep the resync self-contained
    (a write that landed before anyone listed channels would otherwise
    fail to find the tag)."""
    from mycelium_core.models.memory_blob import MemoryBlobTag
    from mycelium_core.models.tag import Tag, TagKind
    from mycelium_core.services import taxonomy

    await taxonomy.ensure_default_memory_channels(session, org_id=org_id)
    channel_id = (
        await session.execute(
            select(Tag.id).where(Tag.kind == TagKind.memory_channel, Tag.system_key == "task")
        )
    ).scalar_one_or_none()
    if channel_id is None:
        return
    try:
        async with session.begin_nested():
            session.add(MemoryBlobTag(blob_id=blob_id, org_id=org_id, tag_id=channel_id))
            await session.flush()
    except IntegrityError:
        # Tag already attached (e.g. inherited path picked it up): no-op.
        return


# ---------------------------------------------------------------- backfill worker


@dataclass(frozen=True)
class UnifiedHit:
    """Result row for the unified /search endpoint.

    The entity ref depends on ``kind``:
      - ``task``: ``task_id`` set (resolved via ``task_index_pointer``).
      - ``note``: ``note_id`` set, and ``part_id`` unless only the title
        matched (resolved via the note's index pointers); ``title`` is the
        note title.
      - ``blob``: none of the above set -- an opaque memory row.
    """

    kind: str  # 'task' | 'note' | 'blob'
    blob_id: uuid.UUID
    task_id: uuid.UUID | None
    title: str | None
    snippet: str | None
    score: float
    # Which filter this hit was retrieved under: 'org' (whole workspace)
    # or 'project' (the caller's project). The task branch is org-wide by
    # default even when project_id is set -- so an agent that passes
    # project_id can SEE that its task hits are NOT project-scoped, instead
    # of silently believing they are (audit finding #5).
    scope: str = "org"
    # Backing blob's embedding model id; 'none' (or None) means the hit is
    # keyword-only (no dense vector) -- surfaced so a caller can see when a
    # result rode FTS alone (audit #8, task 4f3c2207).
    model_id: str | None = None
    # The backing blob's vector was produced from the HEAD of its text only
    # (task ef3f477b): the text is longer than the local embedder's window,
    # so the rest of the document is semantically invisible while the row
    # reads as fully indexed. Carried per hit, not only aggregated, for the
    # same reason ``model_id`` is: the unified meta recomputes over the
    # FINAL list, after the per-note collapse and the cross-kind dedup have
    # changed which hits the caller actually gets.
    embedding_truncated: bool = False
    note_id: uuid.UUID | None = None
    part_id: uuid.UUID | None = None
    # Why this hit ranked here, carried through from ``memory.Hit``: the
    # per-branch entries are 1-BASED RANKS (lexical_exact / lexical_stem /
    # semantic / semantic_hosted), not scores, and only ``rrf`` is a
    # score -- ``score`` above is that same fused value. Without the
    # breakdown a caller cannot tell a hit the lexical branch found from one
    # only the dense branch reached, and the fused number cannot tell them
    # apart either: RRF fuses by rank, so every dense-only hit scores exactly
    # ``0.2/(60+rank)`` whatever its cosine was. ``memory_search`` has
    # surfaced this from the start; the unified search dropped it here.
    # If the cross-encoder ran, it also carries ``rerank``: that one IS a
    # score, the raw logit, on a different scale, and ``score`` above is then
    # the logit rather than the fused RRF (see ``stages/rerank.py``).
    # Empty when no ranked retrieval ran at all, as on the entity-code path.
    scores_by_stage: dict[str, float] = field(default_factory=dict)
    # The OTHER parts of the same note that also matched, best-first, when
    # this hit is the survivor of the per-note collapse below. The slot
    # budget is counted in documents, so the sibling sections do not get
    # slots of their own -- but they are still an answer to the question,
    # and dropping their ids would throw away the only thing the collapse
    # actually destroys. Empty for a task/blob hit and for a note that
    # matched with one part.
    other_part_ids: list[uuid.UUID] = field(default_factory=list)
    # The comment that won this row, when it was a comment of the task or an
    # annotation of the note that matched best (docs/adr/0120): the snippet
    # is then the comment's, and this says which one to open. A comment
    # never has a row of its own.
    comment_id: uuid.UUID | None = None


def _covers_head_only(blob: MemoryBlob) -> bool:
    """Whether this blob's vector was made from the head of its text only.

    A row with no vector has nothing to truncate and is already declared by
    ``keyword_only_hits``, so the two signals stay disjoint and neither can
    absorb the other. The reasoning behind the predicate, and what it does
    not claim, is in ``memory.embedding_covers_head_only``.
    """
    from mycelium_core.config import get_settings

    if blob.embedding is None:
        return False
    from mycelium_core.services import memory as memory_svc

    return memory_svc.embedding_covers_head_only(
        blob.text, window=get_settings().embedder_max_seq_tokens
    )


def _aggregate_unified_meta(metas: list[RetrievalMeta], final: list[UnifiedHit]) -> RetrievalMeta:
    """Fold the per-branch recall metas into one unified meta. ``abstained`` is
    True ONLY when abstention shaped an EMPTY result -- a thin-but-nonempty
    unified result (some branch returned hits) is never mislabelled as "empty
    due to abstain" (audit A-5). Module-level + pure so the invariant is
    unit-testable without calibrating live RRF scores against the floor."""
    from mycelium_core.services import memory as memory_svc

    abstained_metas = [m for m in metas if m.abstained]
    abstained = bool(abstained_metas) and not final
    return memory_svc.RetrievalMeta(
        query_embedded=any(m.query_embedded for m in metas),
        dense_branch_contributed=any(m.dense_branch_contributed for m in metas),
        dense_rejected_by_floor=sum(m.dense_rejected_by_floor for m in metas),
        keyword_only_hits=sum(1 for h in final if (h.model_id or "none") == "none"),
        abstained=abstained,
        abstain_reason=abstained_metas[0].abstain_reason if abstained else None,
        rerank=combine_outcomes(m.rerank for m in metas),
        embedding_truncated_hits=sum(1 for h in final if h.embedding_truncated),
    )


async def search_unified_with_meta(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_id: uuid.UUID | None,
    query: str,
    kinds: list[str],
    tag_ids: list[uuid.UUID],
    channel_keys: list[str],
    limit: int,
    include_archived: bool,
    include_deleted: bool,
    operation_id: str,
    rerank: bool = False,
    rerank_budget_ms: int | None = None,
    task_scope: str = "org",
    due_before: dt.datetime | None = None,
    assignee_handles: list[str] | None = None,
    task_state_id: uuid.UUID | None = None,
    offset: int = 0,
) -> tuple[list[UnifiedHit], RetrievalMeta]:
    """Unified search across tasks, notes and memory blobs.

    ``offset`` pages the ranked list: the branches retrieve ``offset +
    limit`` deep and the page is the slice after ``offset``, so page two is
    the continuation of page one's order rather than a second search with
    its own cut (task cf2e1540: the quick switcher loads more instead of
    stopping at its first page).

    Project scoping is split per kind and each hit carries a ``scope``
    ('org' | 'project') saying which filter it was retrieved under, so a
    caller passing ``project_id`` is never misled about what was scoped.
    ``note`` / ``blob`` hits run against the caller's project when
    ``project_id`` is set (scope 'project'), across every perimeter when it
    is not. The ``task`` branch is org-wide by default; with
    ``task_scope='project'`` it takes the caller's project as its
    perimeter, which admits the project's tasks by their project tag
    (ADR-0114), so its hits are project-scoped too. ``due_before`` /
    ``assignee_handles`` / ``task_state_id`` are post-retrieval facets on
    the task branch (so 'tasks due today assigned to X' is answerable via
    search too). Each kind is an independent retrieve; results merge by
    score descending (RRF already applied inside each branch). A task's or
    a note's own blob is never an opaque ``blob`` row when its kind was
    asked for: its typed branch either shows it or, archived, deleted or
    filtered out, hides it.

    A NOTE TAKES ONE SLOT, however many of its parts matched: the best part
    wins the row and the others ride on it as ``other_part_ids`` (task
    859ad2d3). The retrieve underneath collapses on the blob's recorded
    source, which for a note is the PART, so before this two sections of one
    document could take two slots out of five.
    """
    # Local imports break a static cycle: memory imports nothing from
    # task_search, but task_search imports memory only at call time.
    from mycelium_core.services import lookup as lookup_svc
    from mycelium_core.services import memory as memory_svc

    # An entity code is a LOOKUP, not a similarity question. Searching
    # ``f62ff51d`` asks "which entity is this, and where is it cited", and
    # the only meaningful match for either half is EXACT. Left to the normal
    # pipeline the token gets embedded, and since 8 hex digits carry no
    # meaning its nearest neighbours are arbitrary: five confident, unrelated
    # results for a query that should have returned one row or none.
    #
    # So an id query runs the same branches with ``exact_only``: verbatim FTS
    # only, no embedding, no stemming, no cross-encoder. The prefix
    # resolution is added on top, because that is the half no text retrieval
    # can produce (a note does not contain its own id).
    code_query = lookup_svc.looks_like_entity_code(query)
    window = offset + limit

    # One rerank budget for the whole search, not one per branch: the
    # branches below run one after another, so granting each the full budget
    # would let a three-branch search spend three times what the caller
    # allowed. Each branch gets what the earlier ones left.
    rerank_budget_s = memory_svc.resolve_rerank_budget_ms(rerank_budget_ms) / 1000
    rerank_deadline = time.monotonic() + rerank_budget_s

    def _rerank_remaining_ms() -> int:
        return max(0, int((rerank_deadline - time.monotonic()) * 1000))

    want_task = "task" in kinds
    want_note = "note" in kinds
    want_blob = "blob" in kinds

    # Per-branch recall meta, aggregated at the end so the caller can tell a
    # genuinely-empty result from silently-degraded recall (task 4f3c2207).
    metas: list[RetrievalMeta] = []

    def _aggregate(final: list[UnifiedHit]) -> RetrievalMeta:
        return _aggregate_unified_meta(metas, final)

    if not want_task and not want_note and not want_blob:
        return [], _aggregate([])

    hits: list[UnifiedHit] = []
    # Blobs the per-note collapse in the note branch removed from the page.
    # They are not merely absent: the catch-all 'blob' branch spans every
    # channel, so without this they would come back as opaque rows and take
    # the slot the collapse just freed, through the other door.
    collapsed_note_blobs: set[uuid.UUID] = set()

    if want_task:
        # Task blobs carry project_id=NULL (org-wide memory channel) and their
        # project as a tag. Unscoped, the NULL perimeter is every task of the
        # org; scoped, the project perimeter admits a NULL-perimeter blob by
        # that tag (ADR-0114), so the perimeter alone says it and this branch
        # no longer rebuilds the rule by ANDing the project into tag_ids.
        # ``project_id`` IS the project tag id here (the X-Project-Id the
        # SPA focuses on). The 'task' channel tag is required so notes and
        # manual blobs of the project don't leak into the task surface;
        # user-supplied tag_ids are ANDed on top.
        task_project_scoped = task_scope == "project" and project_id is not None
        task_hit_scope = "project" if task_project_scoped else "org"

        async def _task_page(
            depth: int,
        ) -> tuple[list[UnifiedHit], memory_svc.RetrievalMeta, set[uuid.UUID], int]:
            """``depth`` task-channel blobs, collapsed to one hit per TASK.

            The channel carries a task's own blob and its comments' blobs
            (docs/adr/0120). Both resolve to the task, and the best-ranked of
            them wins the row: a comment hit takes the task's slot, with the
            comment as the snippet, and never a slot of its own. Returns the
            rows, the meta, the blobs the collapse removed (owed to the
            blob-branch dedup) and how many blobs the retrieve produced."""
            rows: list[UnifiedHit] = []
            collapsed: set[uuid.UUID] = set()
            task_hits, task_rmeta = await memory_svc.retrieve_with_meta(
                session,
                org_id=org_id,
                actor_id=actor_id,
                project_id=project_id if task_project_scoped else None,
                query=query,
                operation_id=operation_id,
                limit=depth,
                tag_ids=list(tag_ids),
                channel_key="task",
                rerank=rerank,
                rerank_budget_ms=_rerank_remaining_ms(),
                include_deleted_sources=include_deleted,
                exact_only=code_query,
            )
            if not task_hits:
                return rows, task_rmeta, collapsed, 0
            blob_ids = [h.blob.id for h in task_hits]
            refs = await _resolve_task_refs(session, blob_ids)
            task_meta = await _task_filter_meta(
                session,
                task_ids=list({tid for tid, _cid in refs.values()}),
                include_archived=include_archived,
                include_deleted=include_deleted,
                due_before=due_before,
                assignee_handles=assignee_handles,
                state_id=task_state_id,
            )
            snippets = await _ts_headlines(session, blob_ids=blob_ids, query=query)
            seen: set[uuid.UUID] = set()
            for h in task_hits:
                ref = refs.get(h.blob.id)
                if ref is None:
                    # Stale blob with no live pointer (e.g. orphan from
                    # a race); skip rather than surface a hit that won't
                    # resolve in the SPA.
                    continue
                tid, comment_id = ref
                meta = task_meta.get(tid)
                if meta is None:
                    # Task gone, hidden (archived/deleted), or filtered out
                    # by a due/assignee/state facet.
                    continue
                if tid in seen:
                    # The same task through another of its blobs, ranked
                    # lower: no second row.
                    collapsed.add(h.blob.id)
                    continue
                seen.add(tid)
                rows.append(
                    UnifiedHit(
                        kind="task",
                        blob_id=h.blob.id,
                        task_id=tid,
                        title=meta.title,
                        snippet=snippets.get(h.blob.id),
                        score=h.rrf,
                        scores_by_stage=dict(h.scores_by_stage),
                        scope=task_hit_scope,
                        model_id=h.blob.model_id,
                        embedding_truncated=_covers_head_only(h.blob),
                        comment_id=comment_id,
                    )
                )
            return rows, task_rmeta, collapsed, len(task_hits)

        # Same headroom and the same one-deeper retry as the note branch
        # below, for the same reason: the retrieve deals in blobs and this
        # branch hands back tasks, so a task whose comments all match can eat
        # the window. The retry runs only when the page came back short AND
        # the window was full.
        task_depth = max(window * 2, window)
        task_rows, task_rmeta, task_collapsed, produced = await _task_page(task_depth)
        if len(task_rows) < window and produced >= task_depth:
            deeper = await _task_page(task_depth * 4)
            if len(deeper[0]) > len(task_rows):
                task_rows, task_rmeta, task_collapsed, _ = deeper
        metas.append(task_rmeta)
        collapsed_note_blobs |= task_collapsed
        hits.extend(task_rows)

    if want_note:
        # Note search mirrors the task branch: the 'note' channel tag
        # scopes the retrieve to the notes' blobs (parts, titles and
        # annotations), then we resolve each blob to its note via the
        # index pointers and surface a titled hit that the SPA can route to /notes/:id.
        #
        # A caller that named a project gets that project. A caller that
        # named none gets EVERY perimeter, not the NULL one, and that is the
        # repair rather than a widening for its own sake. Note blobs carry
        # their note's project, so ``project_id=None`` -- which means "the
        # NULL perimeter" here and in three other services -- could never
        # reach a note that belonged to a project. Task blobs live at NULL by
        # design and were therefore always visible, which is why a gold set
        # of twenty questions on 2026-09-07 scored 3 of 6 on tasks and
        # **0 of 14 on notes**: the same one-line predicate, read twice.
        note_scope = memory_svc.ANY_PROJECT if project_id is None else project_id

        async def _note_page(
            depth: int,
        ) -> tuple[list[UnifiedHit], memory_svc.RetrievalMeta, set[uuid.UUID], int]:
            """``depth`` note blobs, collapsed to one hit per NOTE.

            Returns the rows, the branch meta, the blobs the collapse removed
            (the caller owes them to the blob-branch dedup) and how many blobs
            the retrieve actually produced -- which is how the caller tells a
            window eaten by repeats from a corpus with nothing more in it."""
            rows: list[UnifiedHit] = []
            collapsed: set[uuid.UUID] = set()
            note_hits, note_rmeta = await memory_svc.retrieve_with_meta(
                session,
                org_id=org_id,
                actor_id=actor_id,
                project_id=note_scope,
                query=query,
                operation_id=operation_id,
                limit=depth,
                tag_ids=tag_ids,
                channel_key="note",
                rerank=rerank,
                rerank_budget_ms=_rerank_remaining_ms(),
                include_deleted_sources=include_deleted,
                exact_only=code_query,
            )
            if not note_hits:
                return rows, note_rmeta, collapsed, 0
            blob_ids = [h.blob.id for h in note_hits]
            blob_to_ref = await _resolve_note_refs(session, blob_ids)
            blob_to_comment = await _comment_ids(session, blob_ids)
            note_meta = await _note_filter_meta(
                session,
                note_ids=[nid for nid, _pid in blob_to_ref.values()],
                include_archived=include_archived,
                include_deleted=include_deleted,
            )
            snippets = await _ts_headlines(session, blob_ids=blob_ids, query=query)
            # One slot per NOTE, not per part (task 859ad2d3). The retrieve
            # below deals in blobs and its dedupe collapses on the blob's
            # recorded source, which for a note is the PART: two sections of
            # the same document are two sources, so both survived and both
            # took a slot. On a window of five that is 40% of the budget for
            # one document, and it happened on 4 of the 20 questions of the
            # frozen gold set.
            #
            # The A/B on those twenty questions (2026-09-14, prod 2.3.33):
            # recall@5 6/20 and MRR@5 unchanged whether the collapse is on
            # the part or on the note, lists carrying two parts of one note
            # 4/20 -> 0/20, distinct notes shown 56 -> 59. A cap of two per
            # note (the other candidate) is a measured no-op here: every
            # repeat was exactly two, so the cap would have to be one to do
            # anything, which is this rule.
            #
            # The collapse is here and not in the retrieve because the
            # retrieve has no notion of a note: it ranks blobs and knows
            # their provenance, while the unit a reader spends a slot on is
            # the document, and this is the layer that resolves one to the
            # other. What the measure cannot see is the case the gold set
            # has no question for, a second section that was itself the
            # answer; that is why the losing parts are kept on the hit as
            # ``other_part_ids`` instead of being dropped.
            by_note: dict[uuid.UUID, UnifiedHit] = {}
            for h in note_hits:
                ref = blob_to_ref.get(h.blob.id)
                if ref is None:
                    # Blob on the note channel with no live pointer (e.g.
                    # a legacy explicit note write, or an orphan): skip
                    # rather than surface a hit that won't route.
                    continue
                note_id, part_id = ref
                note_m = note_meta.get(note_id)
                if note_m is None:
                    # Note gone or filtered out (soft-deleted/archived).
                    continue
                winner = by_note.get(note_id)
                if winner is not None and winner.part_id is None and part_id is not None:
                    # The title won the row, and it is on the row already: the
                    # best section that matched says where to open the note
                    # and gives the snippet.
                    opened = replace(
                        winner,
                        part_id=part_id,
                        snippet=snippets.get(h.blob.id),
                        comment_id=blob_to_comment.get(h.blob.id),
                    )
                    rows[rows.index(winner)] = by_note[note_id] = opened
                    collapsed.add(h.blob.id)
                    continue
                if winner is not None:
                    # Same document, lower-ranked section: no slot, but the
                    # id travels with the winner so a caller can offer the
                    # other sections without paying for them. An annotation
                    # names its part, which may already be on the row.
                    if (
                        part_id is not None
                        and part_id != winner.part_id
                        and part_id not in winner.other_part_ids
                    ):
                        winner.other_part_ids.append(part_id)
                    collapsed.add(h.blob.id)
                    continue
                hit = UnifiedHit(
                    kind="note",
                    blob_id=h.blob.id,
                    task_id=None,
                    note_id=note_id,
                    part_id=part_id,
                    title=note_m.title,
                    snippet=snippets.get(h.blob.id),
                    score=h.rrf,
                    scores_by_stage=dict(h.scores_by_stage),
                    scope="project" if project_id is not None else "org",
                    model_id=h.blob.model_id,
                    embedding_truncated=_covers_head_only(h.blob),
                    comment_id=blob_to_comment.get(h.blob.id),
                )
                by_note[note_id] = hit
                rows.append(hit)
            return rows, note_rmeta, collapsed, len(note_hits)

        # The retrieve is asked for blobs and the branch now hands back
        # DOCUMENTS, so the window it was given can be eaten by repeats: a
        # note with five matching sections used to fill five of them. The 2x
        # headroom covers the repeats actually seen on the gold set (every
        # one was a single extra section), and when it does not, going once
        # deeper is cheaper than handing back a page one document long --
        # which is the same defect as before, wearing the opposite coat.
        #
        # The second retrieve is conditional on both halves: fewer distinct
        # notes than asked for, AND a window the retrieve filled, which means
        # there was more to see. On a corpus with nothing more it never runs,
        # and with no repeats it never runs either.
        depth = max(window * 2, window)
        note_rows, note_rmeta, collapsed, produced = await _note_page(depth)
        if len(note_rows) < window and produced >= depth:
            deeper_rows, deeper_meta, deeper_collapsed, _ = await _note_page(depth * 4)
            if len(deeper_rows) > len(note_rows):
                note_rows, note_rmeta, collapsed = deeper_rows, deeper_meta, deeper_collapsed
        metas.append(note_rmeta)
        collapsed_note_blobs |= collapsed
        hits.extend(note_rows)

    if want_blob:
        # Channel filter for blob search: if the caller asked for a
        # specific channel via channel_keys, narrow to it; otherwise
        # span every memory channel. We resolve each key one at a time
        # because retrieve() takes a single channel_key (channels are a
        # tag facet ANDed inside the retrieve; for OR-across-channels
        # we'd need multiple retrieves -- out of scope for v1, callers
        # pass at most one channel).
        single_channel = channel_keys[0] if channel_keys else None
        # Same perimeter repair as the note branch above, and for the same
        # reason: a caller that named no project is asking across projects,
        # not asking for the blobs that happen to belong to none.
        blob_scope = memory_svc.ANY_PROJECT if project_id is None else project_id
        blob_hits, blob_rmeta = await memory_svc.retrieve_with_meta(
            session,
            org_id=org_id,
            actor_id=actor_id,
            project_id=blob_scope,
            query=query,
            operation_id=operation_id,
            limit=max(window * 2, window),
            tag_ids=tag_ids,
            channel_key=single_channel,
            rerank=rerank,
            rerank_budget_ms=_rerank_remaining_ms(),
            include_deleted_sources=include_deleted,
            exact_only=code_query,
        )
        metas.append(blob_rmeta)
        if blob_hits:
            # A task's or a note's own blob belongs to its typed branch when
            # that kind was asked for: the branch decides whether it shows
            # (archived, deleted, a due/assignee/state facet), and a blob it
            # left out must not come back here as an opaque row. Before
            # ADR-0114 only the unscoped search could reach a task blob from
            # this branch; under membership the scoped one does too, and an
            # archived task of the project came back as ``kind='blob'``
            # (verification of task ba568e20). When only 'blob' is asked
            # for, they are surfaced as opaque blobs.
            owned_by_branch: set[uuid.UUID] = set()
            if want_task:
                owned_by_branch |= set(
                    await _resolve_task_ids(session, [h.blob.id for h in blob_hits])
                )
            if want_note:
                owned_by_branch |= set(
                    await _resolve_note_refs(session, [h.blob.id for h in blob_hits])
                )
            blob_hits = [h for h in blob_hits if h.blob.id not in owned_by_branch]
        if blob_hits:
            blob_ids = [h.blob.id for h in blob_hits]
            snippets = await _ts_headlines(session, blob_ids=blob_ids, query=query)
            for h in blob_hits:
                hits.append(
                    UnifiedHit(
                        kind="blob",
                        blob_id=h.blob.id,
                        task_id=None,
                        title=None,
                        snippet=snippets.get(h.blob.id),
                        score=h.rrf,
                        scores_by_stage=dict(h.scores_by_stage),
                        scope="project" if project_id is not None else "org",
                        model_id=h.blob.model_id,
                        embedding_truncated=_covers_head_only(h.blob),
                    )
                )

    # Dedup by blob: the catch-all 'blob' branch (channel=None) spans
    # every channel, so a task/note blob also surfaces there as an opaque
    # row. When the same blob was already emitted as a titled kind
    # (task/note), drop the 'blob' duplicate -- keep the row that routes.
    typed_blob_ids = {h.blob_id for h in hits if h.kind in ("task", "note")} | collapsed_note_blobs
    if typed_blob_ids:
        hits = [h for h in hits if not (h.kind == "blob" and h.blob_id in typed_blob_ids)]

    if code_query:
        # The entity the code NAMES, which no text retrieval can find: a note
        # does not contain its own id. Scored above every retrieved hit (the
        # fused RRF scale tops out around 0.03), so it leads and the literal
        # citations follow.
        resolved = await _entity_code_matches(
            session,
            prefix=query,
            want_task=want_task,
            want_note=want_note,
            include_archived=include_archived,
            include_deleted=include_deleted,
        )
        if resolved:
            named = {(h.kind, h.task_id, h.note_id) for h in resolved}
            hits = resolved + [h for h in hits if (h.kind, h.task_id, h.note_id) not in named]

    hits = _fuse_branches(hits) if not code_query else hits
    final = hits[offset:window]
    return final, _aggregate(final)


def _fuse_branches(hits: list[UnifiedHit]) -> list[UnifiedHit]:
    """Order the merged branches by rank-within-branch (RRF), not by score.

    ``hits`` arrives grouped by branch, each group already in its branch's
    order, so a hit's position among its own kind IS its branch rank. The
    fused key is ``1 / (k + rank)``, which is the same rule the per-branch
    fusion uses on its stages and for the same reason: it compares positions,
    which mean the same thing everywhere, instead of scores, which do not
    (see ``_MERGE_RRF_K``).

    What this buys, concretely: the best answer each corpus has always
    reaches the merge. A note that matched a word exactly can lead, and it
    can no longer delete the task that was rank 1 in its own branch. What it
    costs is the other half of the old rule: a branch with nothing relevant
    still places its best hit high, so a page can carry one weak row per
    corpus. That is the known price of fusing heterogeneous lists, and the
    thing that would actually remove it is an ABSOLUTE relevance signal --
    the cross-encoder logit of task f0d24fdb -- not a relative comparison
    between branches, which is what has just been removed.
    """
    ranked: list[tuple[float, float, str, str, UnifiedHit]] = []
    per_kind: dict[str, int] = {}
    for h in hits:
        rank = per_kind.get(h.kind, 0) + 1
        per_kind[h.kind] = rank
        ranked.append((-1.0 / (_MERGE_RRF_K + rank), -h.score, h.kind, str(h.blob_id), h))
    ranked.sort(key=lambda t: (t[0], t[1], t[2], t[3]))
    return [t[4] for t in ranked]


async def _entity_code_matches(
    session: AsyncSession,
    *,
    prefix: str,
    want_task: bool,
    want_note: bool,
    include_archived: bool,
    include_deleted: bool,
) -> list[UnifiedHit]:
    """The entities whose id starts with ``prefix``, shaped as search hits.

    An entity is surfaced only when it has an index blob, because
    ``UnifiedHit`` is keyed on one: everything indexable is indexed, and an
    entity created microseconds ago and not yet flushed is better absent
    than surfaced as a row the click telemetry cannot key.
    """
    from mycelium_core.services import lookup as lookup_svc

    kinds = tuple(k for k, want in (("task", want_task), ("note", want_note)) if want)
    if not kinds:
        return []
    try:
        p = lookup_svc.normalise_prefix(prefix)
    except DomainError:
        # REACHABLE, and deliberately so: ``looks_like_entity_code`` is
        # stricter at the bottom and unbounded at the top, so a 40-char git
        # sha is recognised as a code and arrives here, where it cannot be a
        # UUID prefix. No prefix match is the right answer for it; the
        # verbatim FTS branch beside this one is what can still find it,
        # because a note that quotes a commit contains the string.
        return []
    matches = await lookup_svc.resolve_prefix(
        session,
        prefix=p,
        kinds=kinds,
        include_archived=include_archived,
        include_deleted=include_deleted,
    )
    if not matches:
        return []

    task_ids = [m.id for m in matches if m.kind == "task"]
    note_ids = [m.id for m in matches if m.kind == "note"]
    task_blob: dict[uuid.UUID, uuid.UUID] = {}
    if task_ids:
        task_rows = (
            await session.execute(
                select(TaskIndexPointer.task_id, TaskIndexPointer.blob_id).where(
                    TaskIndexPointer.task_id.in_(task_ids)
                )
            )
        ).all()
        task_blob = {tid: bid for tid, bid in task_rows}
    note_blob: dict[uuid.UUID, tuple[uuid.UUID, uuid.UUID | None]] = {}
    if note_ids:
        # Route to the head of the note's FIRST part: the top of the document
        # is where a reader who followed an id wants to land. Both keys are
        # needed since a part is a SET of chunk blobs: ``ord`` picks the part,
        # ``chunk_index`` picks its head, and without the second the
        # ``setdefault`` below would keep whichever chunk the planner
        # happened to return first.
        note_rows = (
            await session.execute(
                select(
                    NotePartIndexPointer.note_id,
                    NotePartIndexPointer.blob_id,
                    NotePartIndexPointer.part_id,
                )
                .join(NotePart, NotePart.id == NotePartIndexPointer.part_id)
                .where(NotePartIndexPointer.note_id.in_(note_ids))
                .order_by(
                    NotePartIndexPointer.note_id,
                    NotePart.ord,
                    NotePartIndexPointer.chunk_index,
                )
            )
        ).all()
        for nid, bid, pid in note_rows:
            note_blob.setdefault(nid, (bid, pid))
        # A note with a title and no indexed part has the title's blob only.
        title_rows = (
            await session.execute(
                select(NoteTitleIndexPointer.note_id, NoteTitleIndexPointer.blob_id).where(
                    NoteTitleIndexPointer.note_id.in_(note_ids)
                )
            )
        ).all()
        for nid, bid in title_rows:
            note_blob.setdefault(nid, (bid, None))

    out: list[UnifiedHit] = []
    for i, m in enumerate(matches):
        # Preserve the resolver's deliberate order (tasks first, then most
        # recently updated) through the score sort below, which would
        # otherwise re-break ties on kind and blob id.
        #
        # ``scores_by_stage`` stays empty on this path and that is the
        # honest answer, not an omission: nothing was ranked. An entity
        # code is an exact lookup, so there are no branches to report and
        # ``score`` is a position marker rather than a relevance value.
        score = 1.0 - i * 1e-6
        if m.kind == "task":
            bid = task_blob.get(m.id)
            if bid is None:
                continue
            out.append(
                UnifiedHit(
                    kind="task",
                    blob_id=bid,
                    task_id=m.id,
                    title=m.title,
                    snippet=None,
                    score=score,
                    scope="org",
                )
            )
        else:
            ref = note_blob.get(m.id)
            if ref is None:
                continue
            bid, pid = ref
            out.append(
                UnifiedHit(
                    kind="note",
                    blob_id=bid,
                    task_id=None,
                    note_id=m.id,
                    part_id=pid,
                    title=m.title,
                    snippet=None,
                    score=score,
                    scope="org",
                )
            )
    return out


async def search_unified(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_id: uuid.UUID | None,
    query: str,
    kinds: list[str],
    tag_ids: list[uuid.UUID],
    channel_keys: list[str],
    limit: int,
    include_archived: bool,
    include_deleted: bool,
    operation_id: str,
    rerank: bool = False,
    rerank_budget_ms: int | None = None,
    task_scope: str = "org",
    due_before: dt.datetime | None = None,
    assignee_handles: list[str] | None = None,
    task_state_id: uuid.UUID | None = None,
    offset: int = 0,
) -> list[UnifiedHit]:
    """Unified search -> the ranked hits. Thin wrapper over
    :func:`search_unified_with_meta` for callers that don't need the recall
    diagnostics (REST /search, the assistant, the agent runtime); the meta
    variant powers the MCP ``search`` tool."""
    hits, _meta = await search_unified_with_meta(
        session,
        org_id=org_id,
        actor_id=actor_id,
        project_id=project_id,
        query=query,
        kinds=kinds,
        tag_ids=tag_ids,
        channel_keys=channel_keys,
        limit=limit,
        include_archived=include_archived,
        include_deleted=include_deleted,
        operation_id=operation_id,
        rerank=rerank,
        rerank_budget_ms=rerank_budget_ms,
        task_scope=task_scope,
        due_before=due_before,
        assignee_handles=assignee_handles,
        task_state_id=task_state_id,
        offset=offset,
    )
    return hits


async def _resolve_task_refs(
    session: AsyncSession, blob_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[uuid.UUID, uuid.UUID | None]]:
    """Map each blob of the task channel to ``(task_id, comment_id)``: a
    task's own blob through ``task_index_pointer`` (comment None), a comment's
    through ``comment_index_pointer`` (docs/adr/0120)."""
    if not blob_ids:
        return {}
    own = (
        await session.execute(
            select(TaskIndexPointer.blob_id, TaskIndexPointer.task_id).where(
                TaskIndexPointer.blob_id.in_(blob_ids)
            )
        )
    ).all()
    out: dict[uuid.UUID, tuple[uuid.UUID, uuid.UUID | None]] = {
        bid: (tid, None) for bid, tid in own
    }
    comments = (
        await session.execute(
            select(
                CommentIndexPointer.blob_id,
                CommentIndexPointer.task_id,
                CommentIndexPointer.comment_id,
            ).where(
                CommentIndexPointer.blob_id.in_(blob_ids),
                CommentIndexPointer.task_id.is_not(None),
            )
        )
    ).all()
    for bid, tid, cid in comments:
        if tid is not None:
            out[bid] = (tid, cid)
    return out


async def _resolve_task_ids(
    session: AsyncSession, blob_ids: list[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    """Each blob that belongs to a task, its own or one of its comments'."""
    return {bid: tid for bid, (tid, _cid) in (await _resolve_task_refs(session, blob_ids)).items()}


async def _resolve_note_refs(
    session: AsyncSession, blob_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[uuid.UUID, uuid.UUID | None]]:
    """Map each note blob id to ``(note_id, part_id)``: a part's blobs via
    ``note_part_index_pointer``, an annotation's via ``comment_index_pointer``
    (docs/adr/0120), the title's, which is of no part, via
    ``note_title_index_pointer`` (docs/adr/0133). All carry the note
    denormalised, so none joins ``note_part``."""
    if not blob_ids:
        return {}
    rows = (
        await session.execute(
            select(
                NotePartIndexPointer.blob_id,
                NotePartIndexPointer.note_id,
                NotePartIndexPointer.part_id,
            ).where(NotePartIndexPointer.blob_id.in_(blob_ids))
        )
    ).all()
    out: dict[uuid.UUID, tuple[uuid.UUID, uuid.UUID | None]] = {
        bid: (nid, pid) for bid, nid, pid in rows
    }
    titles = (
        await session.execute(
            select(NoteTitleIndexPointer.blob_id, NoteTitleIndexPointer.note_id).where(
                NoteTitleIndexPointer.blob_id.in_(blob_ids)
            )
        )
    ).all()
    out.update({bid: (nid, None) for bid, nid in titles})
    comments = (
        await session.execute(
            select(
                CommentIndexPointer.blob_id,
                CommentIndexPointer.note_id,
                CommentIndexPointer.part_id,
            ).where(
                CommentIndexPointer.blob_id.in_(blob_ids),
                CommentIndexPointer.note_id.is_not(None),
            )
        )
    ).all()
    for bid, nid, pid in comments:
        if nid is not None and pid is not None:
            out[bid] = (nid, pid)
    return out


@dataclass(frozen=True)
class BlobEntity:
    """The task or the note a search blob indexes: what a reader opens."""

    kind: Literal["task", "note"]
    id: uuid.UUID


async def entities_of_blobs(
    session: AsyncSession, blob_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, BlobEntity]:
    """Blob id -> the task or note it indexes: its text, a title, a comment on it.

    A blob missing from the answer is a memory of its own. One written FROM a
    task (``memory_write`` with the task as its source) is among those: the
    task is where it comes from, and opening the task would not show it."""
    ids = list(blob_ids)
    out = {
        bid: BlobEntity(kind="task", id=tid)
        for bid, tid in (await _resolve_task_ids(session, ids)).items()
    }
    out.update(
        {
            bid: BlobEntity(kind="note", id=nid)
            for bid, (nid, _part) in (await _resolve_note_refs(session, ids)).items()
        }
    )
    return out


async def _comment_ids(
    session: AsyncSession, blob_ids: list[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    """Each blob that belongs to a comment, and that comment."""
    if not blob_ids:
        return {}
    rows = (
        await session.execute(
            select(CommentIndexPointer.blob_id, CommentIndexPointer.comment_id).where(
                CommentIndexPointer.blob_id.in_(blob_ids)
            )
        )
    ).all()
    return {bid: cid for bid, cid in rows}


@dataclass(frozen=True)
class _NoteMeta:
    title: str | None


async def _note_filter_meta(
    session: AsyncSession,
    *,
    note_ids: list[uuid.UUID],
    include_archived: bool,
    include_deleted: bool,
) -> dict[uuid.UUID, _NoteMeta]:
    """Batched SELECT of note ids + titles, applying the same
    soft-delete / archived visibility filters as the task branch so a
    hidden note is not surfaced even if its part blob ranked high."""
    if not note_ids:
        return {}
    stmt = select(Note.id, Note.title, Note.deleted_at, Note.is_archived, Note.review_state).where(
        Note.id.in_(note_ids)
    )
    rows = (await session.execute(stmt)).all()
    out: dict[uuid.UUID, _NoteMeta] = {}
    for nid, title, deleted_at, is_archived, review_state in rows:
        # The row-level form of the effective-note predicate: a 'proposed'
        # note is never surfaced through unified search even if its part blob
        # ranked high (belt-and-suspenders with the retrieve-level filter),
        # and the bin needs the explicit opt-in.
        if not note_is_effective(
            review_state=review_state, deleted_at=deleted_at, include_deleted=include_deleted
        ):
            continue
        if is_archived and not include_archived:
            continue
        out[nid] = _NoteMeta(title=title)
    return out


@dataclass(frozen=True)
class _TaskMeta:
    title: str


async def _task_filter_meta(
    session: AsyncSession,
    *,
    task_ids: list[uuid.UUID],
    include_archived: bool,
    include_deleted: bool,
    due_before: dt.datetime | None = None,
    assignee_handles: list[str] | None = None,
    state_id: uuid.UUID | None = None,
) -> dict[uuid.UUID, _TaskMeta]:
    """Single batched SELECT that returns task ids + titles, applying the
    soft-delete / archived filters (and the optional due/assignee/state
    facets) as a WHERE so a hit that ranked high but does not match is
    dropped from the result -- the facets run here, on the rows this pass
    already batch-loads, not as a second query."""
    if not task_ids:
        return {}
    stmt = select(Task.id, Task.title, Task.deleted_at, Task.is_archived).where(
        Task.id.in_(task_ids)
    )
    if state_id is not None:
        stmt = stmt.where(Task.state_id == state_id)
    if due_before is not None:
        # Half-open upper bound; a NULL due_date never matches a due facet.
        stmt = stmt.where(Task.due_date < due_before)
    if assignee_handles:
        stmt = stmt.join(Identity, Identity.id == Task.assignee_id).where(
            Identity.handle.in_(assignee_handles)
        )
    rows = (await session.execute(stmt)).all()
    out: dict[uuid.UUID, _TaskMeta] = {}
    for tid, title, deleted_at, is_archived in rows:
        if deleted_at is not None and not include_deleted:
            continue
        if is_archived and not include_archived:
            continue
        out[tid] = _TaskMeta(title=title)
    return out


async def _ts_headlines(
    session: AsyncSession, *, blob_ids: list[uuid.UUID], query: str
) -> dict[uuid.UUID, str]:
    """Postgres-native snippet: ``ts_headline`` over the blob ``text``
    in the row's OWN language (task b1baaf52) so a stemmed hit is actually
    highlighted, not just an exact one. One pass, no Python-side
    highlighting -- the SPA can re-emphasise tokens if it wants.
    ``MaxFragments=1, MaxWords=20`` keeps the snippet UI-sized."""
    if not blob_ids:
        return {}
    from sqlalchemy import text as sa_text

    sql = sa_text(
        "SELECT id, ts_headline(fts_language::regconfig, text,"
        " plainto_tsquery(fts_language::regconfig, :q),"
        " 'MaxFragments=1, MaxWords=20') AS snippet"
        " FROM memory_blobs"
        " WHERE id = ANY(:ids)"
    )
    rows = (await session.execute(sql, {"q": query, "ids": blob_ids})).all()
    return {row.id: row.snippet for row in rows}


async def run_embedding_backfill(session: AsyncSession, *, batch_size: int = 20) -> int:
    """Re-embed task blobs whose first write timed out.

    Selects blobs flagged ``model_id='none'`` AND tied to a task pointer
    (other blob origins -- e.g. note snapshots -- are out of scope for
    this safety net; the memory service handles them through its own
    write path).

    Race protection: the UPDATE compares against the pointer
    ``content_hash`` captured at SELECT time; if the task was resynced
    between read and write, the pointer hash will have changed and the
    UPDATE matches zero rows (the listener-driven path is authoritative,
    we just skip this round). Returns the number of blobs re-embedded.
    """
    rows = (
        await session.execute(
            select(
                MemoryBlob.id,
                MemoryBlob.org_id,
                MemoryBlob.text,
                TaskIndexPointer.content_hash,
            )
            .join(
                TaskIndexPointer,
                (TaskIndexPointer.blob_id == MemoryBlob.id)
                & (TaskIndexPointer.org_id == MemoryBlob.org_id),
            )
            .where(MemoryBlob.model_id == _NO_EMBED_MODEL)
            .limit(batch_size)
        )
    ).all()
    if not rows:
        return 0
    embedder = _TimeoutEmbedder(get_embedder(), _EMBED_TIMEOUT_S)
    updated = 0
    for blob_id, org_id, body, original_hash in rows:
        if not body:
            continue
        vector, model_id, _tokens = await _safe_embed(embedder, body)
        if vector is None:
            continue
        result: CursorResult[tuple[uuid.UUID, ...]] = await session.execute(  # type: ignore[assignment]
            update(MemoryBlob)
            .where(
                MemoryBlob.id == blob_id,
                MemoryBlob.org_id == org_id,
                MemoryBlob.id.in_(
                    select(TaskIndexPointer.blob_id).where(
                        TaskIndexPointer.blob_id == blob_id,
                        TaskIndexPointer.content_hash == original_hash,
                    )
                ),
            )
            .values(embedding=vector, model_id=model_id, dim=EMBED_DIM)
        )
        if result.rowcount > 0:
            updated += 1
    return updated


async def run_pointer_backfill(session: AsyncSession, *, batch_size: int = 50) -> int:
    """Index tasks that don't have a ``task_index_pointer`` yet.

    The listener path catches every NEW mutation, but tasks that
    pre-date the deploy of task-search never went through it -- they
    live in the DB without a pointer/blob, so /search misses them.
    This sweep picks the first ``batch_size`` unindexed tasks (skipping
    soft-deleted: they would just be resync'd and immediately cleaned
    up by the pointer ``_load_task_with_items`` invariant, and skipping
    ``index_scope='none'``: those have no pointer by design) and runs
    the same ``_resync_task_blob`` the listener would have.

    Returns the count of tasks indexed in this batch. The worker calls
    this every tick so a large backlog drains gradually
    (1538 tasks at batch=50/tick * 60s = ~30 min to full coverage);
    callers that want immediate coverage can hit the
    ``POST /search/reindex`` admin endpoint, which runs the same
    helper synchronously with a larger batch.
    """
    rows = (
        await session.execute(
            select(Task.id)
            .outerjoin(TaskIndexPointer, TaskIndexPointer.task_id == Task.id)
            .where(
                TaskIndexPointer.task_id.is_(None),
                Task.deleted_at.is_(None),
                # A task at ``none`` has no pointer by definition, so without
                # this term it stays a candidate on every tick, fills the
                # batch, and starves the real backlog. The guard in the resync
                # makes it harmless; this makes it free.
                Task.index_scope != IndexScope.none,
            )
            .limit(batch_size)
        )
    ).all()
    if not rows:
        return 0
    indexed = 0
    for (task_id,) in rows:
        try:
            await _resync_task_blob(session, task_id)
            indexed += 1
        except Exception:
            logger.exception("task-search pointer backfill failed for task_id=%s", task_id)
    return indexed
