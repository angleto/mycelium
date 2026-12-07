"""A task returned to a person as a decision (migration 0062, task f17b0650,
docs/adr/0104).

An escalation is a mark on the task, not a state of its workflow: the
workflow is configuration, and a state the server moved tasks into would
have to exist, under one name, in every workflow of every project. While a
task has an open escalation no model moves it, takes it or is handed it by
the queue, and only a person closes the escalation. An escalation is one
reason: several reasons of one task may be open together, at most one per
reason (``uq_task_escalations_open``), and resolving one leaves the others
open, so an answer to one question never hides another.
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, OrgScopedMixin, UUIDPKMixin


class EscalationReason(enum.StrEnum):
    """Why the task came back to a person.

    ``rounds``: the work was sent back from the checking station as many
    times as the workflow allows (``workflow_defs.escalate_after_failures``)
    since the task last came back.
    ``budget``: what the task's possessions cost reached its budget.
    ``spec``: a checker found the acceptance ambiguous or contradictory
    (a send-back with cause ``spec``).
    ``scope``: an agent would cut, split or drop the task, which is a
    person's decision (``tasks.escalate``).

    A round only a person may close is not a reason: it is read from the
    moves when asked (``escalations.waiting_for_a_person``)."""

    rounds = "rounds"
    budget = "budget"
    spec = "spec"
    scope = "scope"


class TaskEscalation(UUIDPKMixin, OrgScopedMixin, Base):
    __tablename__ = "task_escalations"
    __table_args__ = (
        CheckConstraint(
            "reason IN ('rounds', 'budget', 'spec', 'scope')",
            name="reason_known",
        ),
        # Resolved means resolved with what was decided. Who resolved it is
        # named at the resolution (trigger ``task_escalations_resolved_once``)
        # and emptied by its foreign key when that identity is deleted.
        CheckConstraint(
            "(resolved_at IS NULL) = (resolution IS NULL) "
            "AND (resolved_at IS NOT NULL OR resolved_by_identity_id IS NULL)",
            name="resolution_whole",
        ),
        # One open escalation per task and reason: several reasons wait
        # together, and resolving one leaves the others open.
        Index(
            "uq_task_escalations_open",
            "task_id",
            "reason",
            unique=True,
            postgresql_where=sql_text("resolved_at IS NULL"),
        ),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    reason: Mapped[str] = mapped_column(String(16), nullable=False)
    # What the agent proposes the person decide. Required of an agent that
    # raises one; NULL only for a threshold the server detected on a move
    # that carried none (a budget reached by a person's move or an expiry).
    proposal: Mapped[str | None] = mapped_column(Text, nullable=True)
    # What the server measured: the send-backs counted and the threshold,
    # or the spend and the budget.
    detail: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=sql_text("'{}'::jsonb")
    )
    work_round: Mapped[int] = mapped_column(Integer, nullable=False)
    raised_by_identity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("identities.id", ondelete="SET NULL"), nullable=True
    )
    worker_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("agent_workers.id", ondelete="SET NULL"), nullable=True
    )
    raised_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=sql_text("now()"), nullable=False
    )
    resolved_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by_identity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("identities.id", ondelete="SET NULL"), nullable=True
    )
    resolution: Mapped[str | None] = mapped_column(Text, nullable=True)
