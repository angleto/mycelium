"""Time tracking (docs/adr/0002, FR-5). A live timer is a row with
``ended_at IS NULL``; stopping it sets ``ended_at`` and
``duration_seconds``. Partial unique indexes keep one running serial timer
per person, one per person and task, and one per worker (migration 0043).
Billing rate is snapshotted at creation so later rate edits do not rewrite
history."""

from __future__ import annotations

import datetime
import enum
import uuid
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import (
    Base,
    OrgScopedMixin,
    TimestampMixin,
    UUIDPKMixin,
    VersionMixin,
)
from mycelium_core.models.task import ExecKind


class TimeSource(enum.StrEnum):
    timer = "timer"
    manual = "manual"


class TimeEntry(UUIDPKMixin, OrgScopedMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "time_entries"
    __table_args__ = (
        CheckConstraint(
            "ended_at IS NULL OR ended_at >= started_at",
            name="ck_time_entries_interval",
        ),
        CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds >= 0",
            name="ck_time_entries_duration",
        ),
        CheckConstraint(
            "accumulated_seconds >= 0",
            name="ck_time_entries_accumulated",
        ),
        # A finalized entry is not actively running: once ``ended_at`` is
        # set ``resumed_at`` must be NULL (running and paused both keep
        # ``ended_at`` NULL).
        CheckConstraint(
            "ended_at IS NULL OR resumed_at IS NULL",
            name="ck_time_entries_resumed",
        ),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # The worker an agent ran this timer as (docs/adr/0083); NULL for a
    # person's own time. ``user_id`` stays the person either way: they are
    # who the work is billed for. "Agent time" is an entry with a worker.
    worker_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("agent_workers.id"), nullable=True
    )
    # Who wrote a manual entry when it was not the person (docs/adr/0089):
    # the credential kind of the model, and the assistant's identity when
    # the credential is bound to one. Both NULL for the person's own entry.
    # ``user_id`` stays the person: it is their time, billed as theirs.
    entered_by_kind: Mapped[str | None] = mapped_column(String(40), nullable=True)
    entered_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("identities.id", ondelete="SET NULL"), nullable=True
    )
    started_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Pause/resume (migration 0039). A live timer can be paused without
    # being finalized. ``accumulated_seconds`` banks the active seconds
    # of completed run-segments (everything before the current one);
    # ``resumed_at`` is the start of the CURRENT active segment (NOT NULL
    # while running, NULL while paused, NULL once stopped) while
    # ``started_at`` stays the original session start. Live total =
    # ``accumulated_seconds + (server_now - resumed_at)`` while running,
    # ``accumulated_seconds`` while paused; on stop the live segment is
    # banked and the sum frozen into ``duration_seconds``. Still
    # server-authoritative: the client never accumulates.
    accumulated_seconds: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    resumed_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    source: Mapped[TimeSource] = mapped_column(
        SAEnum(TimeSource, name="time_source", native_enum=True, create_type=False),
        nullable=False,
    )
    # Snapshot of the task's executor at entry time so AI-tracked time
    # is distinguishable and never summed into a human's totals.
    executor_kind: Mapped[ExecKind] = mapped_column(
        SAEnum(ExecKind, name="exec_kind", native_enum=True, create_type=False),
        nullable=False,
        server_default="human",
    )
    # Serial (false): classic single running timer, mutually exclusive.
    # Parallel (true): runs concurrently with others (e.g. LLM tasks).
    parallel: Mapped[bool] = mapped_column(nullable=False, server_default="false")
    billable: Mapped[bool] = mapped_column(nullable=False, server_default="true")
    rate_snapshot: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, server_default="EUR")
    # Free-text memo on the entry. Renamed from ``note`` (migration
    # 0041) so it no longer collides with the Note entity / ``note_id``.
    memo: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Provenance: the work note this time was logged in (Proposal A).
    # Billing still rolls up to ``task_id`` (NOT NULL); this is nullable
    # and ``ON DELETE SET NULL`` so deleting the note never deletes
    # billed time, the entry just loses the note link.
    note_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("notes.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
