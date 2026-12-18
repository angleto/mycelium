"""A task's contract and the commitment each attempt at it makes (migration
0104, docs/adr/0124).

The contract is what "done" means for a task, as numbered assertions: each
binds an acceptance command, which passes when it exits 0, or is declared a
judgment, which the checker decides. It is a sequence of revisions, appended
and never rewritten (``task_contract_revisions``): the one in force is the
last. A task a person wrote in prose and never gave assertions has the
contract of one judgment, "the acceptance the description states", written
by the server with the description as it read when the work was taken.

An attempt is the work between two checks: ``tasks.check_round``, which the
database moves when the work leaves a checking station or is reopened
(migration 0100). Each attempt makes a commitment (``task_commitments``),
after Meneguzzi, Telang and Singh (AAAI 2013): conditional until somebody
takes the work, detached at that take, where it freezes the contract in force
and records the base commit and repository, then satisfied by a close,
violated by a send-back, pending while a person is asked, expired when the
attempt ended with nobody having taken it, terminated by a person's release.
The four ending states have no exit, which the database holds whoever writes
(trigger ``task_commitments_transition``); theory/Close.sym proves it of the
model (``TERMINAL_IS_FINAL``, ``VIOLATED_ONLY_FROM_DETACHED``).
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, OrgScopedMixin, UUIDPKMixin


class AssertionKind(enum.StrEnum):
    """How an assertion of the contract is decided. ``command``: by the exit
    code of the command it binds, 0 for a pass, read by the server and never
    declared by the checker. ``judgment``: by the checker, who says pass,
    fail or inconclusive and why."""

    command = "command"
    judgment = "judgment"


class ContractSection(enum.StrEnum):
    """What a contract may say besides its assertions, each read by the
    completeness score (``services.contracts.completeness``). Acceptance is
    the assertions themselves and has no section."""

    goal = "goal"
    scope = "scope"
    io = "io"
    data = "data"
    edge_cases = "edge_cases"
    constraints = "constraints"
    non_changes = "non_changes"


class RevisionAuthor(enum.StrEnum):
    """Who wrote a revision: a person, a model under a worker, or the server
    (the contract of a prose task, written at the take)."""

    person = "person"
    model = "model"
    system = "system"


class CommitmentState(enum.StrEnum):
    """The state of an attempt's commitment. ``detached`` and ``pending``
    are live: the contract is frozen. The four after them are ending
    states, and none has an exit."""

    conditional = "conditional"
    detached = "detached"
    pending = "pending"
    satisfied = "satisfied"
    violated = "violated"
    expired = "expired"
    terminated = "terminated"


LIVE_COMMITMENT_STATES: frozenset[CommitmentState] = frozenset(
    {CommitmentState.detached, CommitmentState.pending}
)
ENDING_COMMITMENT_STATES: frozenset[CommitmentState] = frozenset(
    {
        CommitmentState.satisfied,
        CommitmentState.violated,
        CommitmentState.expired,
        CommitmentState.terminated,
    }
)


class TaskContractRevision(UUIDPKMixin, OrgScopedMixin, Base):
    """One revision of a task's contract, appended. The application's role
    may insert and read these rows, never update nor delete them."""

    __tablename__ = "task_contract_revisions"
    __table_args__ = (
        UniqueConstraint("task_id", "revision", name="uq_task_contract_revisions_task_revision"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        CheckConstraint("author_class IN ('person', 'model', 'system')", name="author_class_known"),
        CheckConstraint("jsonb_typeof(assertions) = 'array'", name="assertions_array"),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    # ``[{number, kind, statement, command}]``, numbered from 1 in order.
    assertions: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    # ``{section: text}`` over ``ContractSection``.
    sections: Mapped[dict[str, str]] = mapped_column(
        JSONB, nullable=False, server_default=sql_text("'{}'::jsonb")
    )
    # The description the prose contract was read from, when the server
    # wrote it: what the checker judges against, whatever the description
    # says later.
    description_snapshot: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Where the task was when the revision was written.
    work_round: Mapped[int] = mapped_column(Integer, nullable=False)
    check_round: Mapped[int] = mapped_column(Integer, nullable=False)
    author_class: Mapped[str] = mapped_column(String(8), nullable=False)
    author_identity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("identities.id", ondelete="SET NULL"), nullable=True
    )
    worker_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("agent_workers.id", ondelete="SET NULL"), nullable=True
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sql_text("now()")
    )


class TaskCommitment(UUIDPKMixin, OrgScopedMixin, Base):
    """The commitment of one attempt (``tasks.check_round``) at a task."""

    __tablename__ = "task_commitments"
    __table_args__ = (
        UniqueConstraint("task_id", "check_round", name="uq_task_commitments_task_check_round"),
        CheckConstraint(
            "state IN ('conditional', 'detached', 'pending', 'satisfied', 'violated', "
            "'expired', 'terminated')",
            name="state_known",
        ),
        CheckConstraint(
            "(state = 'conditional') = (detached_at IS NULL) OR state IN ('expired', 'terminated')",
            name="detached_iff_taken",
        ),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    work_round: Mapped[int] = mapped_column(Integer, nullable=False)
    check_round: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(12), nullable=False)
    # The revision in force at the detach: what the check of this attempt
    # reads, with the revisions a person or a non-author wrote since.
    contract_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The commit and the repository the work started from, as the taker
    # says. One per round: a later attempt of the same round inherits it.
    base_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    repository: Mapped[str | None] = mapped_column(String(500), nullable=True)
    detached_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    detached_by_worker_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("agent_workers.id", ondelete="SET NULL"), nullable=True
    )
    detached_by_identity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("identities.id", ondelete="SET NULL"), nullable=True
    )
    ended_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    verification_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("task_verifications.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sql_text("now()")
    )
