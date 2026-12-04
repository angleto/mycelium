"""Inbound connectors and the items they delivered (migration 0045, docs/adr/0086),
and the tags a connector puts on what it creates (migration 0049, docs/adr/0092).

An ``IngestConnector`` is one external source a person configured: a Zapier
zap, a script. It owns a bearer key (``mycelium_ck_``), stored only as
``keyed_secret`` digests, and decides what its deliveries may become (notes,
tasks) and where they land. It writes as ``acting_user_id``, whose workspace
membership every write re-checks, so removing that person stops the connector.

An ``IngestItem`` is one ``(connector, external_ref)``: the note or task the
reference became. Its unique index is both the idempotency claim and the
upsert key, which is what lets a source deliver the same reference again
(Zapier retries, Plaud re-summarises) without a second note.
"""

from __future__ import annotations

import datetime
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
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import (
    Base,
    OrgScopedMixin,
    TimestampMixin,
    UUIDPKMixin,
    VersionMixin,
)


class IngestKind(enum.StrEnum):
    note = "note"
    task = "task"


class IngestOutcome(enum.StrEnum):
    """What the last delivery of a reference did."""

    created = "created"
    updated = "updated"
    #: Same payload as the last one applied: the stored answer is replayed.
    unchanged = "unchanged"
    #: The payload changed but a person edited the target since the last
    #: delivery: their edit is kept, and for a note the new content is added as
    #: a new part instead of overwriting.
    kept_local_edits = "kept_local_edits"
    #: The target was deleted in Mycelium: a re-delivery does not bring it back.
    target_deleted = "target_deleted"


class IngestConnector(UUIDPKMixin, OrgScopedMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "ingest_connectors"
    __table_args__ = (
        UniqueConstraint("key_hash", name="uq_ingest_connectors_key_hash"),
        UniqueConstraint("key_public_id", name="uq_ingest_connectors_key_public_id"),
        CheckConstraint(
            "length(name) >= 1 AND length(name) <= 120", name="ck_ingest_connectors_name_len"
        ),
        CheckConstraint(
            "length(source) >= 1 AND length(source) <= 64", name="ck_ingest_connectors_source_len"
        ),
        CheckConstraint(
            "cardinality(accepted_kinds) >= 1 "
            "AND accepted_kinds <@ ARRAY['note', 'task']::varchar[]",
            name="ck_ingest_connectors_accepted_kinds",
        ),
        Index(
            "uq_ingest_connectors_previous_key_hash",
            "previous_key_hash",
            unique=True,
            postgresql_where=text("previous_key_hash IS NOT NULL"),
        ),
    )

    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    acting_user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    #: A label for the sending system ("zapier", "plaud"); shown, never matched.
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    accepted_kinds: Mapped[list[str]] = mapped_column(
        ARRAY(String(16)), nullable=False, server_default=text("'{note}'::varchar[]")
    )
    #: Where a delivery that names no project lands. NULL: the acting person's
    #: personal perimeter (docs/adr/0021) for a note, "General" for a task.
    default_project_tag_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tags.id", ondelete="SET NULL"), nullable=True
    )
    key_public_id: Mapped[str] = mapped_column(String(24), nullable=False)
    key_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    previous_key_hash: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    previous_key_expires_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    previous_key_last_used_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    rotated_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_used_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class IngestConnectorTagRole(enum.StrEnum):
    """Which of a connector's two tag lists a row belongs to (docs/adr/0092)."""

    #: On every note or task the connector creates.
    default = "default"
    #: In addition, when the delivery named no project: for a recorder, the
    #: inbox a person triages.
    unplaced = "unplaced"


class IngestConnectorTag(OrgScopedMixin, Base):
    """One generic tag in one of a connector's lists (migration 0049). The
    cascade from ``tags`` is what keeps the lists free of deleted tags."""

    __tablename__ = "ingest_connector_tags"
    __table_args__ = (
        CheckConstraint("role IN ('default', 'unplaced')", name="ck_ingest_connector_tags_role"),
        Index("ix_ingest_connector_tags_tag_id", "tag_id"),
    )

    connector_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingest_connectors.id", ondelete="CASCADE"),
        primary_key=True,
    )
    role: Mapped[str] = mapped_column(String(16), primary_key=True)
    tag_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True
    )


class IngestItem(UUIDPKMixin, OrgScopedMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "ingest_items"
    __table_args__ = (
        Index("uq_ingest_items_connector_ref", "connector_id", "external_ref", unique=True),
        CheckConstraint("kind IN ('note', 'task')", name="ck_ingest_items_kind"),
        CheckConstraint(
            "(kind = 'note' AND task_id IS NULL) OR (kind = 'task' AND note_id IS NULL)",
            name="ck_ingest_items_target_matches_kind",
        ),
        CheckConstraint(
            "last_outcome IN ('created', 'updated', 'unchanged', 'kept_local_edits', "
            "'target_deleted')",
            name="ck_ingest_items_last_outcome",
        ),
        CheckConstraint("length(external_ref) >= 1", name="ck_ingest_items_external_ref_len"),
    )

    connector_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingest_connectors.id", ondelete="CASCADE"),
        nullable=False,
    )
    external_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    note_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("notes.id", ondelete="SET NULL"), nullable=True
    )
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True
    )
    payload_sha256: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    #: The target's version right after the connector's last write. A target
    #: whose version moved past it was edited by someone else since.
    target_version: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_outcome: Mapped[str] = mapped_column(String(24), nullable=False)
    response_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


__all__ = [
    "IngestConnector",
    "IngestConnectorTag",
    "IngestConnectorTagRole",
    "IngestItem",
    "IngestKind",
    "IngestOutcome",
]
