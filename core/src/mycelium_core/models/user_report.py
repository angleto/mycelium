"""A problem a person reported with Mycelium, and its conversation
(docs/adr/0130, migration 0109).

A report lives in the workspace that handles it and is read by that
workspace and by the person who filed it, wherever that person works; the
policies of migration 0109 say so, not the code that queries. A message is
read through its report.
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, UUIDPKMixin


class ReportInterface(enum.StrEnum):
    """Where a report was filed from."""

    web = "web"
    mcp = "mcp"
    cli = "cli"
    api = "api"


class MessageDirection(enum.StrEnum):
    to_reporter = "to_reporter"
    from_reporter = "from_reporter"


class ReporterAction(enum.StrEnum):
    """What a reporter's message asks besides its text. Each is a request:
    the handling workspace decides what it does to the task."""

    confirm = "confirm"
    still_broken = "still_broken"
    withdraw = "withdraw"


class UserReport(UUIDPKMixin, Base):
    __tablename__ = "user_reports"
    __table_args__ = (
        CheckConstraint(
            "interface IN ('web', 'mcp', 'cli', 'api')", name="ck_user_reports_interface"
        ),
        CheckConstraint("btrim(body) <> ''", name="ck_user_reports_body"),
        CheckConstraint("stored_bytes >= 0", name="ck_user_reports_stored_bytes"),
        UniqueConstraint("reporter_user_id", "idempotency_key", name="uq_user_reports_idem"),
    )

    handler_org_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    #: The person the task was created under: what the report writes in the
    #: handling workspace afterwards (a reporter's file, a reopen) is written
    #: as them, with the actor kind ``user_report``.
    handler_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True
    )
    reporter_user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    #: The workspace the reporter filed from, where they are told of replies.
    reporter_org_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="SET NULL"), nullable=True
    )
    #: The reporter's handle when they filed: the handling workspace cannot
    #: read ``users`` of a person who is not its member.
    reporter_handle: Mapped[str] = mapped_column(String(120), nullable=False)
    #: The assistant that filed on the reporter's behalf, by its label.
    filed_by_agent: Mapped[str | None] = mapped_column(String(200), nullable=True)
    interface: Mapped[str] = mapped_column(String(16), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    context: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    stored_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    withdrawn_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    confirmed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class UserReportMessage(UUIDPKMixin, Base):
    __tablename__ = "user_report_messages"
    __table_args__ = (
        CheckConstraint(
            "direction IN ('to_reporter', 'from_reporter')",
            name="ck_user_report_messages_direction",
        ),
        CheckConstraint(
            "action IS NULL OR action IN ('confirm', 'still_broken', 'withdraw')",
            name="ck_user_report_messages_action",
        ),
        CheckConstraint(
            "(direction = 'to_reporter' AND action IS NULL)"
            " OR (direction = 'from_reporter' AND NOT asks_answer)",
            name="ck_user_report_messages_shape",
        ),
        CheckConstraint(
            "btrim(body) <> '' OR action IS NOT NULL", name="ck_user_report_messages_body"
        ),
        CheckConstraint("stored_bytes >= 0", name="ck_user_report_messages_stored_bytes"),
    )

    report_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("user_reports.id", ondelete="CASCADE"), nullable=False
    )
    direction: Mapped[str] = mapped_column(String(16), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    asks_answer: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    action: Mapped[str | None] = mapped_column(String(16), nullable=True)
    author_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    author_handle: Mapped[str] = mapped_column(String(120), nullable=False)
    by_agent: Mapped[str | None] = mapped_column(String(200), nullable=True)
    stored_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    #: A question is closed when the reporter answers it or its author
    #: withdraws it; only a question is ever closed.
    closed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: When the other side first read the message: the reporter for a
    #: message to them, the handling workspace for one from them.
    seen_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
