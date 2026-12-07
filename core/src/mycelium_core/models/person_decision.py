"""A person's decision, written as an act rather than read from a comment
(migration 0063, task b871a510, docs/adr/0102).

A decision not to do a set of tasks (``wontfix``) is something a person
does: a button on the task or on a selection, a command, a call no agent
credential reaches. The server records who decided, why, and which tasks,
and a model closing one of those tasks as ``wontfix`` cites the decision by
its id. Before this, the decision was a comment whose text named the task
with ``@``, and each verification found another way a comment could name a
task the person had not decided about (a quote, a footnote, a list item);
the act has no text to misread.

The database holds the same line as the service: a decision and its tasks
are written only by a session acting as a person, for that person
(``person_decisions_by_a_person``), and neither is deleted by the
application afterwards. A decision is about the work of the round each task
was in when the person decided (``person_decision_tasks.work_round``, set
by the database): a reopen starts other work, which it does not decide.
A person may revoke it, once (``revoked_at``); a revoked decision closes
nothing (ninth verification of task b871a510).
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, OrgScopedMixin, UUIDPKMixin

#: Longest reason a person writes for a decision.
REASON_MAX = 8000


class DecisionKind(enum.StrEnum):
    """What the person decided. ``wontfix``: the tasks are not to be done,
    and a model checking one may close it so."""

    wontfix = "wontfix"


class PersonDecision(UUIDPKMixin, OrgScopedMixin, Base):
    __tablename__ = "person_decisions"
    __table_args__ = (
        CheckConstraint("kind IN ('wontfix')", name="kind_known"),
        CheckConstraint("length(btrim(reason)) > 0", name="reason_given"),
    )

    # Who decided: a person's identity, checked by the database when the row
    # is written. Emptied if that identity is ever removed; the decision was
    # still a person's, and the record of a close that cited it keeps who.
    decided_by_identity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("identities.id", ondelete="SET NULL"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sql_text("now()")
    )
    # When a person revoked it, and who; set by the database, never undone.
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by_identity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("identities.id", ondelete="SET NULL"), nullable=True
    )


class PersonDecisionTask(OrgScopedMixin, Base):
    """A task a decision is about."""

    __tablename__ = "person_decision_tasks"

    decision_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("person_decisions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    task_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    # The task's round when the person decided (set by the database).
    work_round: Mapped[int] = mapped_column(Integer, nullable=False)
