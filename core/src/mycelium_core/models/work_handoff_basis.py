"""What a handoff was written on (migration 0105, docs/adr/0126): the
revision of the work note it closes and the memories it refers to, recorded
when it is written. Read by ``services.work_handoff.basis``."""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import DateTime, ForeignKey, UniqueConstraint
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, OrgScopedMixin, UUIDPKMixin


class WorkHandoffBasis(UUIDPKMixin, OrgScopedMixin, Base):
    """Inserted with the handoff and never updated (the application's role
    cannot); it goes with the part."""

    __tablename__ = "work_handoff_bases"
    __table_args__ = (UniqueConstraint("part_id", name="uq_work_handoff_bases_part_id"),)

    part_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("note_part.id", ondelete="CASCADE"), nullable=False
    )
    # ``entity_revision.id``, with no foreign key: the retention deletes
    # revisions, and one that is gone is not one that was never recorded.
    note_revision_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    memory_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(PG_UUID(as_uuid=True)), nullable=False, server_default=sql_text("'{}'")
    )
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sql_text("now()")
    )


__all__ = ["WorkHandoffBasis"]
