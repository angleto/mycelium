"""A note a model wrote, and the note it wrote it from (docs/adr/0106).

``note_note_link`` with ``hypha_of`` carries the same pair for the graph, but
a link is a person's assertion: it can be drawn between notes nobody
generated, and removed. This row is the fact of the generation. The
application inserts and reads it, never updates nor deletes it (migration
0065); it goes with either note. The erasure of a note reads it to reach what
was generated from the note (``services.note_erasure``), and the database
refuses to commit a note carrying ``origin_model_id`` without one.
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, func
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, OrgScopedMixin


class NoteDerivation(OrgScopedMixin, Base):
    __tablename__ = "note_derivation"
    __table_args__ = (
        CheckConstraint("source_note_id <> derived_note_id", name="ck_note_derivation_not_itself"),
    )

    source_note_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("notes.id", ondelete="CASCADE"),
        primary_key=True,
    )
    derived_note_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("notes.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
