"""One body the ``@`` migration of references rewrote (task 17013870,
migration 0057): the text before and after, and the anchors it moved, so the
rewrite can be taken back body by body.

The row is a copy of the body, so it lives no longer than the body: the body
is named by a foreign key that deletes the row with it, one column per kind
of body, exactly one set, the one ``source`` says (migration 0123,
docs/adr/0106 point 12). A task that becomes a tombstone stays, and the
erasure of a note deletes the rows of such a task itself (``note_erasure``)."""

from __future__ import annotations

import datetime
import uuid
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import InstrumentedAttribute, Mapped, mapped_column
from sqlalchemy.types import DateTime

from mycelium_core.models.base import Base, OrgScopedMixin, UUIDPKMixin

#: The column that names the body of each ``source``.
DOC_COLUMN: dict[str, str] = {
    "note_part": "note_part_id",
    "task": "task_id",
    "comment": "annotation_id",
    "suggestion": "annotation_id",
    "suggestion_text": "annotation_id",
    "checklist": "checklist_item_id",
    "checklist_body": "checklist_item_id",
}

_DOC = "coalesce(note_part_id, task_id, annotation_id, checklist_item_id)"


def _source_names(column: str) -> CheckConstraint:
    sources = ", ".join(f"'{s}'" for s, c in DOC_COLUMN.items() if c == column)
    return CheckConstraint(
        f"(source IN ({sources})) = ({column} IS NOT NULL)",
        name=f"ck_reference_migration_ledger_{column}_source",
    )


class ReferenceMigrationLedger(UUIDPKMixin, OrgScopedMixin, Base):
    __tablename__ = "reference_migration_ledger"
    __table_args__ = (
        CheckConstraint(
            "num_nonnulls(note_part_id, task_id, annotation_id, checklist_item_id) = 1",
            name="ck_reference_migration_ledger_one_body",
        ),
        *(_source_names(c) for c in dict.fromkeys(DOC_COLUMN.values())),
        Index(
            "uq_reference_migration_ledger_live",
            "org_id",
            "source",
            text(_DOC),
            unique=True,
            postgresql_where=text("undone_at IS NULL"),
        ),
    )

    source: Mapped[str] = mapped_column(String(24), nullable=False)
    note_part_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "note_part.id", ondelete="CASCADE", name="fk_reference_migration_ledger_note_part_id"
        ),
        index=True,
    )
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tasks.id", ondelete="CASCADE", name="fk_reference_migration_ledger_task_id"),
        index=True,
    )
    annotation_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "comments.id", ondelete="CASCADE", name="fk_reference_migration_ledger_annotation_id"
        ),
        index=True,
    )
    checklist_item_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "task_checklist_items.id",
            ondelete="CASCADE",
            name="fk_reference_migration_ledger_checklist_item_id",
        ),
        index=True,
    )
    before: Mapped[str] = mapped_column(Text, nullable=False)
    after: Mapped[str] = mapped_column(Text, nullable=False)
    edits: Mapped[int] = mapped_column(Integer, nullable=False)
    # ``[{"id": <annotation>, "before": {field: value}, "after": {...}}]``:
    # the anchor fields of each annotation the rewrite moved with the text.
    anchors: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    written_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    undone_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    @classmethod
    def doc(cls, source: str) -> InstrumentedAttribute[uuid.UUID | None]:
        """The column naming a body of ``source``."""
        attr: InstrumentedAttribute[uuid.UUID | None] = getattr(cls, DOC_COLUMN[source])
        return attr

    @property
    def doc_id(self) -> uuid.UUID:
        """The body this row copies, whichever column names it."""
        value: uuid.UUID | None = getattr(self, DOC_COLUMN[self.source])
        if value is None:  # pragma: no cover - ck_reference_migration_ledger_one_body
            raise ValueError(f"ledger row {self.id} names no body")
        return value
