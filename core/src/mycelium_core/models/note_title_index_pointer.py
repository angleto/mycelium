"""The search blob of a note's title (migration 0132, docs/adr/0133).

One row per note, one blob per row: a title is at most 300 characters, so it
is never chunked. The provenance of the blob is ``('note_title', note_id)``.
The title is not part of a part's text, so a rename and an edit of a part
write different rows.

``content_hash`` is the hash of the indexed title: the resync returns early
when it has not changed.

FK direction mirrors the other pointers: a simple FK to the note, composite
``(blob_id, org_id)`` into ``memory_blobs``, which is partitioned by org.
Deleting the blob or the note cascades the row; every hard-delete path erases
the blob by provenance (``note_title_search``).
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import (
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    PrimaryKeyConstraint,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base

#: ``blob_sources.source_kind`` of the blob; the source is the note.
NOTE_TITLE_SOURCE_KIND = "note_title"


class NoteTitleIndexPointer(Base):
    __tablename__ = "note_title_index_pointer"
    __table_args__ = (
        PrimaryKeyConstraint("note_id", name="pk_note_title_index_pointer"),
        UniqueConstraint("blob_id", name="uq_note_title_index_pointer_blob_id"),
        ForeignKeyConstraint(
            ["blob_id", "org_id"],
            ["memory_blobs.id", "memory_blobs.org_id"],
            ondelete="CASCADE",
            name="fk_note_title_index_pointer_blob_id_memory_blobs",
        ),
    )

    note_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("notes.id", ondelete="CASCADE"), nullable=False
    )
    org_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    blob_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    content_hash: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
