"""The register of the memories served and used (docs/adr/0135, migration
0139). Identifiers, numbers and instants only: never a text."""

from __future__ import annotations

import datetime
import enum
import uuid
from decimal import Decimal

from sqlalchemy import CheckConstraint, ForeignKey, ForeignKeyConstraint, Index, func, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import DateTime, Integer, Numeric, String

from mycelium_core.models.base import Base, UUIDPKMixin


class ExposureEvent(enum.StrEnum):
    """What happened to a memory."""

    #: Its text was given to a caller by a recall.
    served = "served"
    #: Somebody asked for it by its id. A weak sign of use: a recall gives
    #: the text itself, and an agent uses it without opening anything.
    opened = "opened"
    #: A comment, a check report or a note names it: the sign of use.
    cited = "cited"


class RecallSurface(enum.StrEnum):
    """What gave a memory to its reader. A path that recalls memories names
    one of these, or a test says which path does not
    (``core/tests/test_memory_exposures.py``)."""

    whoami = "whoami"
    memory_recall = "memory_recall"
    memory_search = "memory_search"
    search = "search"
    task_context = "task_context"
    start_context = "start_context"
    assistant = "assistant"
    email_draft = "email_draft"


class CitingKind(enum.StrEnum):
    """Where a citation is written."""

    comment = "comment"
    check_report = "check_report"
    note_part = "note_part"
    task = "task"


class MemoryExposure(UUIDPKMixin, Base):
    __tablename__ = "memory_exposure"
    __table_args__ = (
        CheckConstraint("event IN ('served', 'opened', 'cited')", name="ck_memory_exposure_event"),
        CheckConstraint(
            "(event = 'served') = (call_id IS NOT NULL AND rank IS NOT NULL"
            " AND surface IS NOT NULL AND probability IS NOT NULL)",
            name="ck_memory_exposure_served",
        ),
        CheckConstraint(
            "(event = 'cited') = (source_kind IS NOT NULL AND source_id IS NOT NULL)",
            name="ck_memory_exposure_cited",
        ),
        CheckConstraint(
            "probability > 0 AND probability <= 1", name="ck_memory_exposure_probability"
        ),
        ForeignKeyConstraint(
            ["blob_id", "org_id"],
            ["memory_blobs.id", "memory_blobs.org_id"],
            ondelete="CASCADE",
            name="fk_memory_exposure_blob_id_memory_blobs",
        ),
        Index("ix_memory_exposure_org_at", "org_id", "at", "id"),
        Index("ix_memory_exposure_blob_id", "blob_id"),
        Index(
            "uq_memory_exposure_citation",
            "blob_id",
            "source_kind",
            "source_id",
            unique=True,
            postgresql_where=text("event = 'cited'"),
        ),
        *(
            Index(f"ix_memory_exposure_{c}", c, postgresql_where=text(f"{c} IS NOT NULL"))
            for c in ("worker_id", "task_id", "lease_id")
        ),
    )

    org_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    blob_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    event: Mapped[str] = mapped_column(String(8), nullable=False)
    # Served: one row for each memory a call gave, ranked from 1 in the order
    # it gave them. ``probability`` is how likely the memory was to be served,
    # which a replay divides by: 1 while the choice is not random.
    call_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    rank: Mapped[int | None] = mapped_column(Integer, nullable=True)
    surface: Mapped[str | None] = mapped_column(String(24), nullable=True)
    probability: Mapped[Decimal | None] = mapped_column(Numeric(7, 6), nullable=True)
    # Cited: the text that names the memory. No foreign key: four tables.
    source_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    source_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    # Who, and for what: the working session, the task it was on and the hold
    # it had on it. Each is unlinked when what it names goes; the session goes
    # with the person who opened it.
    worker_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("agent_workers.id", ondelete="SET NULL"), nullable=True
    )
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True
    )
    lease_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("task_leases.id", ondelete="SET NULL"), nullable=True
    )
