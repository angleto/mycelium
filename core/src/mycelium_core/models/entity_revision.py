"""Recovery history for task/note edits (``entity_revision``).

A complete snapshot of an editable entity (task or note) at a point in
time, plus the channel, actor and editing window that produced it.
Polymorphic on ``entity_kind`` so task and note share the same table,
indices, service and UI.

Sealed rows (``sealed_at`` non-NULL) are immutable: a DB trigger
raises on UPDATE. Coalescing into an open row (``sealed_at IS NULL``)
is the only allowed mutation. Restoring produces a NEW row with
``restored_from`` set, never an in-place rewrite.

See migration ``0006_entity_revision`` for the table contract.
"""

from __future__ import annotations

import datetime
import enum
import uuid
from typing import Any

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, OrgScopedMixin, UUIDPKMixin


class RevisionLabelAuthor(enum.StrEnum):
    """Who wrote a revision's label: the class of the caller that set it
    (``services.caller``). ``model`` covers an agent and a person's words
    turned into calls by a model (Telegram, stdio)."""

    person = "person"
    model = "model"
    system = "system"


class EntityRevision(UUIDPKMixin, OrgScopedMixin, Base):
    __tablename__ = "entity_revision"

    # ``task`` | ``note``. CHECK constraint at the DB level keeps the
    # set closed; the polymorphic FK is enforced by the cascade
    # triggers on ``tasks`` and ``notes`` (Postgres has no native
    # polymorphic FK).
    entity_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    # Full snapshot AFTER the edits of the window. Shape is per-kind;
    # the service module owns the (kind -> field-set) contract.
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    # Union of fields touched within the window. Lets the UI show
    # "title, description" chips without diffing two snapshots.
    changed_fields: Mapped[list[str]] = mapped_column(ARRAY(Text()), nullable=False, default=list)
    # ``web`` is the only coalescing channel; the others write sealed
    # rows on arrival.
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    actor_kind: Mapped[str] = mapped_column(String(40), nullable=False)
    actor_subject_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    # The working session the caller named, stamped by the database from
    # ``app.current_worker`` on insert (migration 0079, docs/adr/0115).
    worker_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    # Client-supplied UUID that ties together the keystrokes of a
    # single editing session (X-Edit-Session-Id header from the SPA).
    # NULL for non-web channels.
    edit_session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    version_from: Mapped[int] = mapped_column(BigInteger, nullable=False)
    version_to: Mapped[int] = mapped_column(BigInteger, nullable=False)
    edit_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    started_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_edit_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    sealed_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Set when this revision is the result of a restore: points at the
    # source revision. The current row stays a normal sealed revision
    # so the timeline shows the restore as a discrete event.
    restored_from: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("entity_revision.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Free-text "speaking name" of a revision in the history timeline,
    # set or cleared by the PATCH on a task, note or annotation revision
    # (edited inline in the web timeline) or by a system migration that says
    # what it changed (``migrate_references``). NULL means "no label"; the
    # timeline then shows the changed_fields list. The server no longer
    # writes one through a model: the worker job that did was removed (task
    # 160c6565, docs/adr/0116 point 3). The column stayed because people
    # write it and the API and the web timeline read it.
    # Sealed rows: the immutability trigger
    # (``trg_entity_revision_no_update_sealed``) compares a fixed list of
    # columns, and neither this one nor ``summary_author`` is in it, so a
    # label can be set after the fact.
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Who wrote ``summary``, NULL exactly when it is NULL (CHECK in the
    # migration that adds it). Set by ``entity_revisions.set_summary`` from the class of the
    # session's caller, never from an argument. LIMIT: every label that
    # existed when that migration ran is ``model``, except the two fixed
    # texts of ``migrate_references`` (``system``): until then the column
    # did not exist and the labeller and a person wrote the same field, so a
    # person's label written before it reads as generated (14,646 of 14,650
    # production revisions had a label on 2026-12-21, almost all the
    # labeller's: comment 858c5c07 on task 160c6565).
    summary_author: Mapped[RevisionLabelAuthor | None] = mapped_column(
        SAEnum(
            RevisionLabelAuthor,
            name="revision_label_author",
            native_enum=True,
            create_type=False,
        ),
        nullable=True,
    )
