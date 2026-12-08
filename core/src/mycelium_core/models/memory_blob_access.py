"""One access to a memory blob, recorded by a search and not yet folded into
the blob (docs/adr/0110, migration 0069).

A search used to add one to ``memory_blobs.access_count`` on every hit inside
its own transaction, which held a row lock on each hit until commit; two
searches whose hits overlapped in different orders deadlocked, and Postgres
failed one of them (task d997654d). The read path now only appends here: an
INSERT takes no lock on any blob row, so two searches can never wait on each
other. ``services.memory_access.fold`` is the single writer that moves these
rows into the blob counters, in a common key order.

No foreign key to ``memory_blobs``, on purpose: checking one would take a
KEY SHARE lock on the blob row from the read path, and a search would wait
on (and could deadlock with) a transaction deleting that blob. A row whose
blob is gone is dropped by the next fold. It holds the blob id and a time,
never content.
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import BigInteger, Identity, Index, func
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import DateTime

from mycelium_core.models.base import Base, OrgScopedMixin


class MemoryBlobAccess(OrgScopedMixin, Base):
    __tablename__ = "memory_blob_accesses"
    __table_args__ = (
        # The pending part of a count is read per blob, within the workspace.
        Index("ix_memory_blob_accesses_org_blob", "org_id", "blob_id"),
    )

    # Identity order is the fold's claim order: oldest first, bounded batch.
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    blob_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    accessed_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
