"""Paired installations that file problem reports here (migration 0110,
docs/adr/0130 decisions 14-17).

Platform-wide and without a tenant, like ``system_settings``: only the
platform administrator's routes and the intake surface reach them.
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    PrimaryKeyConstraint,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, UUIDPKMixin


class SourceStatus(enum.StrEnum):
    #: Created, never paired: there is no key, nothing it signs is accepted.
    pending = "pending"
    active = "active"
    #: Refused from now on. The key is kept so a request it signs is told it
    #: is revoked rather than invalid, which tells the installation to stop.
    revoked = "revoked"


class ReportSource(UUIDPKMixin, Base):
    __tablename__ = "report_sources"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'active', 'revoked')", name="ck_report_sources_status"
        ),
        CheckConstraint(
            "public_key IS NULL OR octet_length(public_key) = 32",
            name="ck_report_sources_public_key",
        ),
        CheckConstraint(
            "status <> 'active' OR public_key IS NOT NULL", name="ck_report_sources_active_key"
        ),
        CheckConstraint("btrim(name) <> ''", name="ck_report_sources_name"),
        Index(
            "ix_report_sources_pairing_code_digest",
            "pairing_code_digest",
            unique=True,
            postgresql_where=text("pairing_code_digest IS NOT NULL"),
        ),
    )

    name: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    #: The public half of the Ed25519 key the installation generated; the
    #: private half never leaves it.
    public_key: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    key_fingerprint: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: Keyed digest of the outstanding one-time pairing code, never the code.
    pairing_code_digest: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    pairing_expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: What the installation said about itself when it paired.
    client_info: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    paired_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: Reversible: while set every request it signs is refused right after
    #: its signature, before its body is read. The key is kept.
    suspended_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class ReportSourceToken(Base):
    """A token accepted once: kept as long as its signature could still verify."""

    __tablename__ = "report_source_tokens"
    __table_args__ = (
        PrimaryKeyConstraint("source_id", "jti", name="pk_report_source_tokens"),
        Index("ix_report_source_tokens_expires_at", "expires_at"),
    )

    source_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("report_sources.id", ondelete="CASCADE")
    )
    jti: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ReportFeedEntry(Base):
    """One row per report a source filed; ``seq`` moves on each change the
    source can read. Kept by the triggers of migrations 0110 and 0113: a change
    leaves it null, and the commit numbers it, so nobody else reads a null."""

    __tablename__ = "report_feed"
    __table_args__ = (
        Index("ix_report_feed_source_seq", "source_id", "seq"),
        Index("ix_report_feed_unnumbered", "source_id", postgresql_where=text("seq IS NULL")),
    )

    report_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("user_reports.id", ondelete="CASCADE"),
        primary_key=True,
    )
    source_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("report_sources.id", ondelete="CASCADE"),
        nullable=False,
    )
    seq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
