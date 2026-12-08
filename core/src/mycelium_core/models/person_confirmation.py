"""An act reserved to a person, proposed by a model and waiting for the
person to confirm it (migration 0077, task 6568cd4d, docs/adr/0066
amendment of 2026-12-08).

An MCP caller may be a person asking through a model or an agent on its
own: the server cannot tell, so it treats every call as a model's. A call to
an act reserved to a person writes one of these rows instead of acting: the
operation, its arguments exactly as they will run, and the state of each
object it acts on. The person confirms it in the web app, in their own
session, and the operation runs then, as theirs; the row keeps who proposed
it.

The database holds what the row promises: the proposer is read from the
session that inserts it, never from the caller; the operation, its
arguments and the objects' state are not writable afterwards; a row is
decided once, by the person it is for, in a session that is a person's,
before it expires.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, OrgScopedMixin, UUIDPKMixin


class PersonConfirmation(UUIDPKMixin, OrgScopedMixin, Base):
    __tablename__ = "person_confirmations"
    __table_args__ = (
        CheckConstraint(
            "outcome IS NULL OR outcome IN ('confirmed', 'declined')", name="outcome_known"
        ),
        CheckConstraint("(decided_at IS NULL) = (outcome IS NULL)", name="decision_whole"),
    )

    #: The person whose act it is: the user the proposing credential acts for.
    person_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    operation: Mapped[str] = mapped_column(String(120), nullable=False)
    #: The arguments as they will run: validated and dumped by the operation.
    params: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: sha256 of ``params`` in canonical JSON; the confirmation names it.
    params_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    #: Each object the act touches and its state when it was proposed.
    targets: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    #: Who proposed it, stamped by the database from the inserting session.
    proposed_by_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    proposed_by_subject: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    proposed_by_identity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("identities.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sql_text("now()")
    )
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: What the operation answered, when confirmed.
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
