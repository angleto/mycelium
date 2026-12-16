"""Idempotency claims for state-changing endpoints that must not repeat.

A client ``Idempotency-Key`` header on compose / transmit / credit-note is
claimed atomically (insert-on-conflict-do-nothing in the SAME transaction as the
mutation), so a network retry never files a second fiscal document. The claim is
unique on ``(issuer_profile_id, endpoint, idempotency_key)`` -- scoped to the
ISSUER, not the key, so a key rotation or re-mint mid-retry keeps the dedupe.

A second principal was added for the capture endpoints (``POST /tasks``,
``POST /notes``), where the caller is a person in a workspace rather than an
issuer: ``(org_id, actor_id, endpoint, idempotency_key)``. Exactly one of the
two is set per row, enforced by a CHECK, and each is served by a PARTIAL
unique index -- NULLs are distinct in a unique index, so one constraint over a
nullable ``issuer_profile_id`` would make every actor claim unique by accident
and deduplicate nothing. ``org_id`` is in the actor key and not in the issuer
key because an issuer profile already implies one workspace, while one person
retrying in two workspaces must not have the second capture read as a replay
of the first.

``request_hash`` (sha256 of the canonical request) lets a re-use of the same key
with a different body be a 409/422 rather than silently returning the first
result. ``response_snapshot`` is filled in the mutation's transaction (NULL
while a claim is in flight): the invoice API keeps the response, which holds
cessionario PII and is reachable by the GDPR-erase path; an actor's create keeps
only the created id (``services/idempotency``). Rows carry ``created_at``, but
nothing purges a client's key: it lives as long as its row (measured
2026-12-16, no reader of the table outside the claim module). An executor's
step key (``task_id`` and ``check_round`` set, task 3aa8edfe) ends with the
round of verification of the task it names. FORCE RLS, like ``event_outbox``.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, LargeBinary, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import (
    Base,
    OrgScopedMixin,
    TimestampMixin,
    UUIDPKMixin,
)


class ApiIdempotency(UUIDPKMixin, OrgScopedMixin, TimestampMixin, Base):
    __tablename__ = "api_idempotency"
    __table_args__ = (
        CheckConstraint(
            "num_nonnulls(issuer_profile_id, actor_id) = 1",
            name="ck_api_idempotency_one_principal",
        ),
        Index(
            "uq_api_idempotency_issuer_claim",
            "issuer_profile_id",
            "endpoint",
            "idempotency_key",
            unique=True,
            postgresql_where=text("issuer_profile_id IS NOT NULL"),
        ),
        Index(
            "uq_api_idempotency_actor_claim",
            "org_id",
            "actor_id",
            "endpoint",
            "idempotency_key",
            unique=True,
            postgresql_where=text("actor_id IS NOT NULL AND task_id IS NULL"),
        ),
        # An executor's step key (migration 0100): one call of one step of a
        # task's round, so the endpoint is not part of what it names.
        CheckConstraint(
            "(task_id IS NULL) = (check_round IS NULL) "
            "AND (task_id IS NULL OR actor_id IS NOT NULL)",
            name="ck_api_idempotency_step_round",
        ),
        Index(
            "uq_api_idempotency_step_claim",
            "org_id",
            "actor_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("task_id IS NOT NULL"),
        ),
        Index(
            "ix_api_idempotency_task_round",
            "task_id",
            "check_round",
            postgresql_where=text("task_id IS NOT NULL"),
        ),
        Index("ix_api_idempotency_created_at", "created_at"),
    )

    # Exactly one of the two is set. The issuer branch is the invoice API;
    # the actor branch is a person capturing into a workspace.
    issuer_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("issuer_profiles.id", ondelete="CASCADE"),
        nullable=True,
    )
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
    )
    endpoint: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    # sha256 of the canonical request body; guards against key reuse with a
    # different payload.
    request_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    # Filled after the mutation commits; NULL between claim and completion.
    response_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Set on an executor's step key only: the task and round it names, the
    # round being what ends it (``trg_tasks_step_keys_end``, migration 0100).
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=True,
    )
    check_round: Mapped[int | None] = mapped_column(Integer, nullable=True)


__all__ = ["ApiIdempotency"]
