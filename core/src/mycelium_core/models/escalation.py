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
    ``unattributed``: a model whose principal nobody could name worked in
    the round and the task reached a checking station, so no model can
    close it: only a person does. It stops nothing (``stops_models``): the
    models may still check the work and send it back, and the person is
    told that the close is theirs. Nobody resolves it: it ends with the
    round, when a person closes the task or the task leaves the checking
    station (``escalations.end_unattributed``)."""

    rounds = "rounds"
    budget = "budget"
    spec = "spec"
    scope = "scope"
    unattributed = "unattributed"

    @property
    def stops_models(self) -> bool:
        """Whether a task waiting with this reason is out of the models'
        hands (the triggers of migration 0062, ``escalations.waiting``)."""
        return self is not EscalationReason.unattributed


#: The reasons that stop the models, as SQL reads them.
STOPPING_REASONS = tuple(r.value for r in EscalationReason if r.stops_models)


class TaskEscalation(UUIDPKMixin, OrgScopedMixin, Base):
    __tablename__ = "task_escalations"
    __table_args__ = (
        CheckConstraint(
            "reason IN ('rounds', 'budget', 'spec', 'scope', 'unattributed')",
            name="reason_known",
        ),
        # Resolved means someone ended it, with what was decided: the
        # person, or for ``unattributed`` whoever's move ended the round.
        CheckConstraint(
            "(resolved_at IS NULL) = (resolved_by_identity_id IS NULL) "
            "AND (resolved_at IS NULL) = (resolution IS NULL)",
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
