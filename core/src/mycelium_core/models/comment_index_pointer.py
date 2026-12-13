"""The set of search blobs of one comment (migration 0092, docs/adr/0120).

A comment on a task, or an annotation on a note part, is its own source in
the search index: one blob per chunk, chunked like a note part, with
provenance ``('comment', id)``. Each row names the comment's parent, the
task or the note and part, which is what the unified search resolves a hit
to and what the parent's tag sync and rescope walk to reach its comments'
blobs.

``content_hash`` is a property of the comment, replicated on every row of
the set, for the reason ``note_part_index_pointer`` gives: the no-op path
reads it off chunk 0.

FK direction mirrors the other pointers: simple FKs to the comment and its
parent, composite ``(blob_id, org_id)`` into ``memory_blobs``, which is
partitioned by org. Deleting the blob cascades the row; deleting the
comment or its parent cascades the row too, and every hard-delete path
erases the blobs by provenance first (``comment_search``).
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    PrimaryKeyConstraint,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base


class CommentIndexPointer(Base):
    __tablename__ = "comment_index_pointer"
    __table_args__ = (
        PrimaryKeyConstraint("comment_id", "chunk_index", name="pk_comment_index_pointer"),
        UniqueConstraint("blob_id", name="uq_comment_index_pointer_blob_id"),
        ForeignKeyConstraint(
            ["blob_id", "org_id"],
            ["memory_blobs.id", "memory_blobs.org_id"],
            ondelete="CASCADE",
            name="fk_comment_index_pointer_blob_id_memory_blobs",
        ),
        CheckConstraint(
            "(task_id IS NOT NULL AND note_id IS NULL AND part_id IS NULL) "
            "OR (task_id IS NULL AND note_id IS NOT NULL AND part_id IS NOT NULL)",
            name="ck_comment_index_pointer_one_parent",
        ),
        Index(
            "ix_comment_index_pointer_task_id",
            "task_id",
            postgresql_where=sql_text("task_id IS NOT NULL"),
        ),
        Index(
            "ix_comment_index_pointer_note_id",
            "note_id",
            postgresql_where=sql_text("note_id IS NOT NULL"),
        ),
        Index(
            "ix_comment_index_pointer_part_id",
            "part_id",
            postgresql_where=sql_text("part_id IS NOT NULL"),
        ),
    )

    comment_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("comments.id", ondelete="CASCADE"),
        nullable=False,
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    org_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    blob_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=True
    )
    note_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("notes.id", ondelete="CASCADE"), nullable=True
    )
    part_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("note_part.id", ondelete="CASCADE"), nullable=True
    )
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
