"""Which blobs are humus, and which sources a search withholds.

A humus atom (a note the decomposition pipeline flagged with
``humus_flag``, ADR-0039) is retrieved like any other note: it takes the
place its own match earns. It used to have a parallel source of its own,
fused with a boost and capped at 30% of the slots; ADR-0034 (amendment of
2026-12-23) says what was measured and why both are gone. What is left of
the policy on this path is the marker: a hit says it comes from archived
material, read from the note itself.
"""

from __future__ import annotations

import uuid

from sqlalchemy import ColumnElement, String, and_, cast, or_, select
from sqlalchemy.orm import aliased

from mycelium_core.models.annotation import Annotation
from mycelium_core.models.comment_index_pointer import CommentIndexPointer
from mycelium_core.models.memory_blob import BlobSource, MemoryBlob
from mycelium_core.models.note import Note
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.task import Task
from mycelium_core.models.task_index_pointer import TaskIndexPointer
from mycelium_core.services.note_effective import effective_note_clause, review_gated

# The marker a hit from archived material carries (the SPA's leaf icon).
HUMUS_PROVENANCE = "humus"


def humus_blob_predicate(org_id: uuid.UUID) -> ColumnElement[bool]:
    """SQL predicate selecting blobs whose source note carries
    ``humus_flag``. A note blob is ``BlobSource(source_kind='note_part',
    source_id=str(part.id))`` (services.note_search) and ``humus_flag``
    lives on ``notes``, so the join is blob -> note_part -> note. The
    ``note_part`` filter bounds the join to note blobs; ``NotePart.id`` is
    cast to text (always safe) to meet the text ``source_id`` column."""
    conds = [
        BlobSource.source_kind == "note_part",
        BlobSource.org_id == org_id,
        Note.humus_flag.is_(True),
        # Effective source notes only: a humus atom awaiting human review
        # (ADR-0043 D2) or sitting in the bin (task c5da112c) is out of the
        # walk. The base ``ineffective_source_blob_exclusion`` already
        # withholds it from every branch; this keeps the humus predicate
        # correct standalone (it is also used outside the pipeline, e.g. the
        # free wander set). Read from the shared note predicate so this copy
        # cannot drift the way the ~10 hand-written ones did (task f8402e7f).
        effective_note_clause(),
    ]
    return MemoryBlob.id.in_(
        select(BlobSource.blob_id)
        .join(NotePart, cast(NotePart.id, String) == BlobSource.source_id)
        .join(Note, Note.id == NotePart.note_id)
        .where(*conds)
    )


def proposed_note_blob_exclusion(org_id: uuid.UUID) -> ColumnElement[bool]:
    """SQL predicate EXCLUDING blobs whose source note is an autonomously-
    generated proposal held at the review gate (pending or declined,
    ``note_effective.review_gated``, ADR-0043 D2). ANDed into
    ``memory.retrieve``'s base ``tag_clauses`` so the lexical and dense stages
    both withhold a proposed note in one place.
    Unconditional: when no proposed note exists the subquery is empty and the
    ``NOT IN`` is a no-op, so behaviour is byte-identical.

    Subsumed by :func:`ineffective_source_blob_exclusion` on the retrieval
    path (which also withholds soft-deleted sources); kept for callers and
    tests that need the proposed-only predicate in isolation."""
    return MemoryBlob.id.notin_(
        select(BlobSource.blob_id)
        .join(NotePart, cast(NotePart.id, String) == BlobSource.source_id)
        .join(Note, Note.id == NotePart.note_id)
        .where(
            BlobSource.source_kind == "note_part",
            BlobSource.org_id == org_id,
            review_gated(),
        )
    )


def ineffective_source_blob_exclusion(
    org_id: uuid.UUID, *, include_deleted: bool = False
) -> ColumnElement[bool]:
    """The blob-side effective-source predicate: EXCLUDE every blob whose
    source row is not currently effective (task c5da112c).

    This is the single place where "which source states keep their blobs
    retrievable" is defined for the memory surfaces:

    - a note that is an unreviewed autonomous proposal
      held at the review gate (pending or declined, ADR-0043 D2, ADR-0075) or SOFT-DELETED
      (``deleted_at`` set) withholds every blob carrying ``note_part``
      provenance from it -- the same join shape the proposed-only
      exclusion always used, so pointer-less legacy part blobs are
      covered too, and a consolidated blob is (conservatively) withheld
      while ANY of its member parts belongs to an ineffective note;
    - a soft-deleted task withholds its INDEX blob only, resolved via
      ``task_index_pointer`` (the ``task_search`` loader deliberately
      keeps the blob in place on soft-delete and defers visibility to
      search time -- this is that search-time filter for the blob
      surfaces). The pointer leg is deliberate: ``('task', id)`` in
      ``blob_sources`` is ALSO how independent agent memories cite the
      task they came from, and those must NOT vanish with the task.

    The perimeter is DERIVED from the source row at query time, so there
    is no duplicated state to maintain on delete/restore and no
    divergence window: restoring a note or task makes its blobs
    retrievable again with no re-index. Hard deletion is the
    complementary path: the provenance/pointer rows die with the row, so
    these joins no longer see the blob -- which is why every hard-delete
    path must erase the index blobs itself (``memory.
    erase_blobs_for_sources`` / the retention sweep) instead of relying
    on this predicate. Unconditional NOT IN: with no ineffective source
    the subqueries are empty and the clause is a no-op (all three
    subquery columns are NOT NULL, so the anti-join cannot poison).

    Deliberately NOT hidden: blobs whose only tie to a trashed row is
    whole-entity citation provenance (``('note', id)`` / ``('task',
    id)``) -- the kind namespace is shared with legacy index rows, but
    an independent memory citing a source must survive that source's
    trip to the trash.

    ``include_deleted=True`` is the unified /search opt-in ("show me the
    bin too"): it drops ONLY the soft-delete legs. The ADR-0043
    ``proposed`` withholding is not an option and always stands."""
    ineffective_note: ColumnElement[bool] = review_gated()
    if not include_deleted:
        ineffective_note = or_(ineffective_note, Note.deleted_at.is_not(None))
    ineffective_note_blobs = (
        select(BlobSource.blob_id)
        .join(NotePart, cast(NotePart.id, String) == BlobSource.source_id)
        .join(Note, Note.id == NotePart.note_id)
        .where(
            BlobSource.source_kind == "note_part",
            BlobSource.org_id == org_id,
            ineffective_note,
        )
    )
    # A comment's blobs are withheld with the comment, and with the task or
    # the note it was written on (docs/adr/0120): a comment is seen where its
    # parent is and no wider. Through the pointer, which names the parent;
    # the gate of the note always stands, the soft-delete legs only without
    # ``include_deleted``. The outer joins leave the parent's columns NULL
    # on the side the comment is not on, so each leg reads only its own.
    comment_note = aliased(Note, name="comment_note")
    comment_task = aliased(Task, name="comment_task")
    ineffective_comment: ColumnElement[bool] = and_(
        CommentIndexPointer.note_id.is_not(None), review_gated(comment_note)
    )
    if not include_deleted:
        ineffective_comment = or_(
            ineffective_comment,
            Annotation.deleted_at.is_not(None),
            comment_task.deleted_at.is_not(None),
            comment_note.deleted_at.is_not(None),
        )
    ineffective_comment_blobs = (
        select(CommentIndexPointer.blob_id)
        .join(Annotation, Annotation.id == CommentIndexPointer.comment_id)
        .outerjoin(comment_task, comment_task.id == CommentIndexPointer.task_id)
        .outerjoin(comment_note, comment_note.id == CommentIndexPointer.note_id)
        .where(CommentIndexPointer.org_id == org_id, ineffective_comment)
    )
    if include_deleted:
        return and_(
            MemoryBlob.id.notin_(ineffective_note_blobs),
            MemoryBlob.id.notin_(ineffective_comment_blobs),
        )
    deleted_task_blobs = (
        select(TaskIndexPointer.blob_id)
        .join(Task, Task.id == TaskIndexPointer.task_id)
        .where(
            TaskIndexPointer.org_id == org_id,
            Task.deleted_at.is_not(None),
        )
    )
    return and_(
        MemoryBlob.id.notin_(ineffective_note_blobs),
        MemoryBlob.id.notin_(deleted_task_blobs),
        MemoryBlob.id.notin_(ineffective_comment_blobs),
    )
