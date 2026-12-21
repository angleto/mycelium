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
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    SmallInteger,
    String,
    Text,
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
    #: The note was erased (docs/adr/0106). The reference's row stays, with
    #: nothing of the note in it, so a re-delivery writes nothing.
    erased = "erased"


class RoutingState(enum.StrEnum):
    """Where an item stands with the router (migration 0066, docs/adr/0107).
    NULL on an item nobody asked to route."""

    #: Queued: the worker decides it at ``routing_due_at``.
    pending = "pending"
    #: Moved out of the fallback into the project the router chose.
    routed = "routed"
    #: Left in the fallback; ``routing_suggested_project_id`` says where the
    #: router would have put it, when it had a candidate.
    kept = "kept"
    #: Not decided: the note was gone, or a person had already placed it.
    skipped = "skipped"


class RoutingReason(enum.StrEnum):
    """Why the router decided what it did. Each value is a closed outcome of
    ``services.ingest_routing``; a value it does not know fails to load."""

    #: Moved: allowed, above the score and the margin.
    confident = "confident"
    #: Kept: the best project scored under the threshold or too close to
    #: the second.
    below_threshold = "below_threshold"
    #: Kept: the best project is not in the connector's allowed list.
    not_allowed = "not_allowed"
    #: Kept: the best project is the fallback itself.
    fallback_best = "fallback_best"
    #: Kept: no project had enough notes to compare with.
    no_candidates = "no_candidates"
    #: Kept: the note never got a vector to compare (its text was not
    #: embedded within the retries).
    no_embedding = "no_embedding"
    #: Skipped: the note was deleted or erased; its item is a tombstone.
    target_gone = "target_gone"
    #: Skipped: a person moved the note before the router ran.
    placed_by_person = "placed_by_person"
    #: Kept: routing was switched off on the connector while it waited.
    disabled = "disabled"
    #: Kept: deciding raised every time it was tried (the person lost access
    #: to the note, the project vanished mid-move).
    failed = "failed"


class IngestConnectorMode(enum.StrEnum):
    """How items reach a connector (docs/adr/0097)."""

    #: An external system delivers with the connector's key (docs/adr/0086).
    push = "push"
    #: Mycelium reads from a connected source through an adapter.
    pull = "pull"


class SyncInterval(enum.StrEnum):
    """How often a pull connector reads its source on its own. A value fits
    ``ingest_connectors.sync_interval`` (eight characters) and is listed in
    its check constraint."""

    manual = "manual"
    every_15m = "15m"
    every_30m = "30m"
    hourly = "hourly"
    every_3h = "3h"
    every_6h = "6h"
    every_12h = "12h"
    daily = "daily"


class SyncOutcome(enum.StrEnum):
    ok = "ok"
    #: Some recordings could not be read or written; the rest were.
    partial = "partial"
    failed = "failed"


class IngestConnector(UUIDPKMixin, OrgScopedMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "ingest_connectors"
    __table_args__ = (
        UniqueConstraint("key_hash", name="uq_ingest_connectors_key_hash"),
        UniqueConstraint("key_public_id", name="uq_ingest_connectors_key_public_id"),
        # The target of the routing list's composite key (migration 0066).
        UniqueConstraint("id", "org_id", name="uq_ingest_connectors_id_org_id"),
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
        CheckConstraint("mode IN ('push', 'pull')", name="ck_ingest_connectors_mode"),
        CheckConstraint(
            "(mode = 'push' AND key_hash IS NOT NULL AND key_public_id IS NOT NULL "
            "AND expires_at IS NOT NULL AND adapter IS NULL AND sync_interval IS NULL) "
            "OR (mode = 'pull' AND key_hash IS NULL AND key_public_id IS NULL "
            "AND previous_key_hash IS NULL AND adapter IS NOT NULL "
            "AND sync_interval IS NOT NULL)",
            name="ck_ingest_connectors_mode_shape",
        ),
        CheckConstraint(
            "sync_interval IS NULL OR sync_interval IN "
            "('manual', '15m', '30m', 'hourly', '3h', '6h', '12h', 'daily')",
            name="ck_ingest_connectors_sync_interval",
        ),
        CheckConstraint(
            "last_sync_outcome IS NULL OR last_sync_outcome IN ('ok', 'partial', 'failed')",
            name="ck_ingest_connectors_last_sync_outcome",
        ),
        CheckConstraint(
            "takes_over_connector_id IS NULL OR mode = 'pull'",
            name="ck_ingest_connectors_takeover_is_pull",
        ),
        Index(
            "ix_ingest_connectors_pull_due",
            "next_sync_at",
            postgresql_where=text("mode = 'pull' AND revoked_at IS NULL"),
        ),
        Index("ix_ingest_connectors_mcp_connection_id", "mcp_connection_id"),
        # One live pull connector per replaced push connector (migration
        # 0058): two would each bind the same delivered notes and both read
        # them as theirs. A revoked taker no longer syncs, so it frees the slot.
        Index(
            "uq_ingest_connectors_live_takeover",
            "takes_over_connector_id",
            unique=True,
            postgresql_where=text("takes_over_connector_id IS NOT NULL AND revoked_at IS NULL"),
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
    #: The key's columns are NULL on a pull connector, which has no key.
    key_public_id: Mapped[str | None] = mapped_column(String(24), nullable=True)
    key_hash: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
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
    expires_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_used_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # --- pull (migration 0053, docs/adr/0097) ---------------------------------
    mode: Mapped[str] = mapped_column(String(8), nullable=False, server_default=text("'push'"))
    #: The source adapter's name (``sources`` registry): ``plaud``.
    adapter: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: The acting person's connection the adapter reads through.
    mcp_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("mcp_connections.id", ondelete="SET NULL"),
        nullable=True,
    )
    sync_interval: Mapped[str | None] = mapped_column(String(8), nullable=True)
    #: Tag a note memo, call or meeting from how many people speak
    #: (docs/adr/0097, decision 8). On unless the person turns it off.
    type_from_speakers: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true"), default=True
    )
    #: The adapter's own position in the source (opaque to the sync).
    sync_cursor: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    next_sync_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: A person asked for a sync now; cleared when a run claims the connector.
    sync_requested_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sync_started_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: The running sync's lease: renewed between items, NULL when none runs.
    sync_claimed_until: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_sync_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_sync_outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    last_sync_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_sync_counts: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    #: Route what it delivers unplaced into an allowed project by content
    #: (migration 0066, docs/adr/0107). Off unless a person turns it on.
    routing_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    #: The push connector whose deliveries of the same source this pull
    #: connector binds before writing anything (migration 0054, docs/adr/0097).
    takes_over_connector_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingest_connectors.id", ondelete="SET NULL"),
        nullable=True,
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


class IngestConnectorRouteProject(OrgScopedMixin, Base):
    """One project a connector may route into (migration 0066). The cascade
    from ``tags`` keeps the list free of deleted projects, and both keys carry
    ``org_id``, so the table refuses a project or a connector of another
    workspace whoever writes the row."""

    __tablename__ = "ingest_connector_route_projects"
    __table_args__ = (
        Index("ix_ingest_connector_route_projects_tag_id", "project_tag_id"),
        ForeignKeyConstraint(
            ["connector_id", "org_id"],
            ["ingest_connectors.id", "ingest_connectors.org_id"],
            name="fk_ingest_connector_route_projects_connector_id",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["project_tag_id", "org_id"],
            ["tags.id", "tags.org_id"],
            name="fk_ingest_connector_route_projects_project_tag_id",
            ondelete="CASCADE",
        ),
    )

    connector_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    project_tag_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)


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
            "'target_deleted', 'erased')",
            name="ck_ingest_items_last_outcome",
        ),
        CheckConstraint("length(external_ref) >= 1", name="ck_ingest_items_external_ref_len"),
        CheckConstraint(
            "routing_state IS NULL OR routing_state IN ('pending', 'routed', 'kept', 'skipped')",
            name="routing_state",
        ),
        CheckConstraint(
            "routing_state IS NULL "
            "OR (kind = 'note' AND routing_state = 'pending' AND routing_due_at IS NOT NULL "
            "AND routing_decided_at IS NULL) "
            "OR (kind = 'note' AND routing_state <> 'pending' AND routing_decided_at IS NOT NULL "
            "AND routing_reason IS NOT NULL)",
            name="routing_shape",
        ),
        Index(
            "ix_ingest_items_routing_due",
            "routing_due_at",
            postgresql_where=text("routing_state = 'pending'"),
        ),
        Index(
            "ix_ingest_items_routing_note",
            "note_id",
            postgresql_where=text("routing_state IS NOT NULL"),
        ),
        # Composite with org_id, so a decision cannot name a project of
        # another workspace (migration 0066). SET NULL names the project
        # column alone: a bare SET NULL would null org_id too.
        ForeignKeyConstraint(
            ["routing_suggested_project_id", "org_id"],
            ["tags.id", "tags.org_id"],
            name="fk_ingest_items_routing_suggested_project_id",
            ondelete="SET NULL (routing_suggested_project_id)",
        ),
        ForeignKeyConstraint(
            ["routing_fallback_project_id", "org_id"],
            ["tags.id", "tags.org_id"],
            name="fk_ingest_items_routing_fallback_project_id",
            ondelete="SET NULL (routing_fallback_project_id)",
        ),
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
    #: A pulled item only (docs/adr/0097): each section's part and the part
    #: version the sync left, the fingerprints of what arrived, the audio.
    pull_state: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    #: Until when a recording still missing a section is read again.
    recheck_until: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # --- routing (migration 0066, docs/adr/0107) -------------------------------
    routing_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    routing_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: Cosine similarity of the note to the best project's centroid.
    routing_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: The best score minus the second best.
    routing_margin: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: The classifier, its version and the embedding model whose vectors it
    #: read (``ingest_routing.Calibration.version``).
    routing_model: Mapped[str | None] = mapped_column(Text, nullable=True)
    routing_suggested_project_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    #: The project the note was created in, before the router ran.
    routing_fallback_project_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    routing_due_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    routing_decided_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    routing_attempts: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default=text("0"), default=0
    )


__all__ = [
    "IngestConnector",
    "IngestConnectorMode",
    "IngestConnectorRouteProject",
    "IngestConnectorTag",
    "IngestConnectorTagRole",
    "IngestItem",
    "IngestKind",
    "IngestOutcome",
    "RoutingReason",
    "RoutingState",
    "SyncInterval",
    "SyncOutcome",
]
