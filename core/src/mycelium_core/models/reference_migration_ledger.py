"""One body the ``@`` migration of references rewrote (task 17013870,
migration 0057): the text before and after, and the anchors it moved, so the
rewrite can be taken back body by body."""

from __future__ import annotations

import datetime
import uuid
from typing import Any

from sqlalchemy import Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import DateTime

from mycelium_core.models.base import Base, OrgScopedMixin, UUIDPKMixin


class ReferenceMigrationLedger(UUIDPKMixin, OrgScopedMixin, Base):
    __tablename__ = "reference_migration_ledger"

    source: Mapped[str] = mapped_column(String(24), nullable=False)
    doc_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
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
