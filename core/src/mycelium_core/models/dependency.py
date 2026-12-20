"""Typed task dependency (FR-3): FS/SS/FF/SF + working-time lag/lead,
whose inequalities are docs/adr/0004. The set forms a DAG; cycle
detection is in the service layer. CPM scheduling consumes these in F3."""

from __future__ import annotations

import datetime as dt
import enum
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    Text,
    UniqueConstraint,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import (
    Base,
    OrgScopedMixin,
    TimestampMixin,
    UUIDPKMixin,
    VersionMixin,
)

#: Longest reason of a dependency: a sentence or two, read beside a title.
REASON_MAX = 500


class DependencyType(enum.StrEnum):
    FS = "FS"
    SS = "SS"
    FF = "FF"
    SF = "SF"


class TaskDependency(UUIDPKMixin, OrgScopedMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "task_dependencies"
    __table_args__ = (
        UniqueConstraint(
            "predecessor_id",
            "successor_id",
            "type",
            name="uq_task_dependencies_predecessor_id",
        ),
        CheckConstraint(
            "predecessor_id <> successor_id",
            name="ck_task_dependencies_no_self",
        ),
        CheckConstraint(
            f"btrim(reason) <> '' AND char_length(reason) <= {REASON_MAX}",
            name="ck_task_dependencies_reason",
        ),
    )

    predecessor_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
    )
    successor_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    type: Mapped[DependencyType] = mapped_column(
        SAEnum(
            DependencyType,
            name="dependency_type",
            native_enum=True,
            create_type=False,
        ),
        nullable=False,
    )
    lag_working_minutes: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # Why the successor waits, in the words of whoever set it. NULL: set
    # before reasons were recorded (migration 0108), never "no reason given".
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class RemovedDependency(UUIDPKMixin, OrgScopedMixin, Base):
    """A dependency that was removed, kept so it can be put back equal, under
    the same ``id`` (migration 0108, docs/adr/0129). Written by
    ``dependencies.remove_dependency``, consumed by ``restore_dependency``."""

    __tablename__ = "removed_dependencies"

    predecessor_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), index=True
    )
    successor_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), index=True
    )
    type: Mapped[DependencyType] = mapped_column(
        SAEnum(DependencyType, name="dependency_type", native_enum=True, create_type=False)
    )
    lag_working_minutes: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    set_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    removed_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=sql_text("now()")
    )
