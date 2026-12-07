"""Task: primary unit. State is a workflow state (FR-6); scheduler
fields arrive in F3 (FR-4, docs/adr/0004). Executor = human user or LLM
agent."""

from __future__ import annotations

import datetime
import enum
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy import Enum as SAEnum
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
from mycelium_core.models.index_scope import IndexScope


class ExecKind(enum.StrEnum):
    human = "human"
    llm_agent = "llm_agent"


class ScheduleMode(enum.StrEnum):
    auto = "auto"
    manual = "manual"


class SchedulePolicy(enum.StrEnum):
    """Resource-leveling objective, selected per recompute run
    (docs/adr/0025, P1). Not persisted on the task: it is a knob of the
    recompute call (like ``as_of``), so it lives with the task enums but
    has no column. Every policy is fully deterministic (id final
    tie-break) -- see ``scheduler._policy_key``."""

    fastest = "fastest"
    cheapest = "cheapest"
    balanced = "balanced"
    throughput = "throughput"


class ConstraintKind(enum.StrEnum):
    none = "none"
    SNET = "SNET"  # start no earlier than
    MSO = "MSO"  # must start on
    MFO = "MFO"  # must finish on


class Necessity(enum.StrEnum):
    must = "must"
    should = "should"
    could = "could"


class Task(UUIDPKMixin, OrgScopedMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint(
            "(budget_tokens IS NULL OR budget_tokens >= 0) "
            "AND (budget_credits IS NULL OR budget_credits >= 0) "
            "AND (budget_seconds IS NULL OR budget_seconds >= 0)",
            name="budget_not_negative",
        ),
    )

    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="3")
    # Eisenhower inputs (1..5, 1 = most pressing). Mandatory since
    # migration 0102 with Low/Low (4/4) as the server default ---
    # every task carries a position on the matrix, and ``priority``
    # is the derived view of it (importance * urgency, clamped 1..25).
    importance: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="4")
    urgency: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="4")
    start_date: Mapped[datetime.date | None] = mapped_column(Date, nullable=True)
    # Promoted from DATE to TIMESTAMPTZ in migration 0005 so the
    # deadline can carry an optional time-of-day. Date-only entries
    # land at 23:59:59 UTC (end-of-day) — that's also the backfill
    # rule, so legacy "due tomorrow" tasks still expire at the end
    # of the day, not at midnight UTC.
    due_date: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    state_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workflow_states.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    # The worker that passed the task into the checking station it is in
    # now: the worker held the task and moved it on, by set_state or by a
    # pull, into a state flagged ``checks_work`` at the time of the move.
    # Any other move clears it -- into a state that is not a station, a
    # person's, the system's, a reopen. The close guard
    # (``task_leases.assert_may_close``) reads it as one of the two ways a
    # worker is an author of the round (``task_leases.round_author``,
    # migration 0060): the worker that handed the work in does not close it.
    # A position, not a history, so it needs no clock (migrations 0029 and
    # 0030).
    handed_over_by_worker_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("agent_workers.id", ondelete="SET NULL"),
        nullable=True,
    )
    # How many times the task has been reopened: left a state that ends the
    # work for one that does not (migration 0060). A lease records the round
    # it was taken in, and the close guard reads the authors of the work in
    # the current round only (``task_leases.round_author``). A counter
    # rather than a time, so that the lease row and the move that reopened
    # the task are compared without reading two clocks.
    work_round: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # Who checks the work when it reaches a checking station (migration
    # 0060), distinct from ``assignee_id``, which is who does it. NULL: any
    # worker that is not an author of the round checks it. A person here is
    # a person who asked to verify it, and a model does not close the task
    # while it is (``task_leases.assert_may_close``); only a person removes
    # or replaces a person here (``tasks.set_verifier``).
    verifier_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("identities.id", ondelete="SET NULL"),
        nullable=True,
    )
    estimate_effort_h: Mapped[Decimal | None] = mapped_column(Numeric(8, 2), nullable=True)
    # What the task's possessions may cost before it comes back to a person
    # (migration 0062, ``escalations.after_spend``): model tokens and
    # credits as their holders report them, and seconds held as the server
    # measures them, summed over every lease of the task. NULL: no limit.
    # Set by a person only (``tasks.set_budget``).
    budget_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    budget_credits: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    budget_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    parent_task_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tasks.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # docs/adr/0028 Stage C: identity-first addressing.
    # ``assignee_id`` is the FK into ``identities`` — single source of
    # truth for *who* should work on the task (user or ai_assistant).
    # The legacy ``executor_user_id`` and ``assignee_handle`` columns
    # are gone (resolved through Identity instead).
    assignee_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("identities.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # ``executor_kind`` stays as the *fallback routing hint* used by
    # the scheduler ONLY when the task has no ``assignee_id``: it
    # tells the dispatcher whether an unassigned task should be
    # routed to the human pool (default) or to the llm_agent pool
    # (so an "unassigned llm task" can still be picked up by an
    # agent). When ``assignee_id`` is set, the kind is derived from
    # the joined ``identities.kind`` and this column is ignored. We
    # do **not** keep it in sync with the assignee.
    executor_kind: Mapped[ExecKind] = mapped_column(
        SAEnum(ExecKind, name="exec_kind", native_enum=True, create_type=False),
        nullable=False,
        server_default="human",
    )
    # Accountability (docs/adr/0028): always a real user, never an
    # AI. Default at creation = ``created_by``. ``ON DELETE RESTRICT``
    # forces a transfer before deleting the user.
    owner_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    # Capabilities this task needs from its executor (docs/adr/0025 P2
    # admission control). An llm task is eligible for an ``llm_agent``
    # executor iff this set is a subset of the executor's
    # ``capability_tags`` (empty = any enabled agent). ``text[]`` (the
    # flat-string-list norm); matching is Python set containment.
    required_capabilities: Mapped[list[str]] = mapped_column(
        ARRAY(Text()), nullable=False, server_default=text("'{}'")
    )
    # NULL = inherit the project's default_billable (or true with no
    # project); true/false = explicit per-task override.
    billable: Mapped[bool | None] = mapped_column(nullable=True)
    is_archived: Mapped[bool] = mapped_column(nullable=False, server_default="false")
    # Contract-net (docs/adr/0025, P4): the lightweight "announced /
    # awaiting claim" flag. Set by ``POST /tasks/{id}/offer`` (owner),
    # cleared on ``claim`` (the claimant becomes a TaskAssignee) -- a
    # single transient per-task boolean, no bid table (full bidding is
    # beyond P4's minimal contract-net; the llm_agent "award" is the P2
    # admission dispatch, not re-implemented here).
    offered: Mapped[bool] = mapped_column(nullable=False, server_default="false")
    deleted_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # docs/adr/0028 + migrations 0091/0092: single creator pointer.
    # Identity is polymorphic (user | ai_assistant), so this one column
    # tells the full story: who actually clicked "create" — the human
    # in SPA, or the AI assistant via MCP. The human accountability
    # ground stays on ``owner_id`` (always a real user); the human
    # under an AI-created task is derivable through
    # ``identities.ai_assistant_id → ai_assistants.user_id``.
    created_by_identity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("identities.id", ondelete="SET NULL"),
        nullable=True,
    )
    # migration 0093: when the principal is an mcp_token, we also
    # record the token id directly so AI authorship survives a "bare"
    # token (assistant_id IS NULL — pre-migration 0059 credentials).
    # ai_assistants.label / agent_tokens.name then provides the display
    # label and the SPA renders the bot icon regardless.
    created_by_token_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("agent_tokens.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Scheduler fields (F3). Defaults keep earlier phases unaffected.
    remaining_effort_h: Mapped[Decimal | None] = mapped_column(Numeric(8, 2), nullable=True)
    actual_start: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    schedule_mode: Mapped[ScheduleMode] = mapped_column(
        SAEnum(
            ScheduleMode,
            name="schedule_mode",
            native_enum=True,
            create_type=False,
        ),
        nullable=False,
        server_default="auto",
    )
    constraint_kind: Mapped[ConstraintKind] = mapped_column(
        SAEnum(
            ConstraintKind,
            name="constraint_kind",
            native_enum=True,
            create_type=False,
        ),
        nullable=False,
        server_default="none",
    )
    constraint_date: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    is_milestone: Mapped[bool] = mapped_column(nullable=False, server_default="false")
    # Personal-domain attributes (F4b, docs/adr/0014).
    monetary_cost: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    location: Mapped[str | None] = mapped_column(String(200), nullable=True)
    necessity: Mapped[Necessity] = mapped_column(
        SAEnum(Necessity, name="necessity", native_enum=True, create_type=False),
        nullable=False,
        server_default="should",
    )
    # Opt-out from automatic search indexing. ``none`` deletes this
    # task's blob and keeps the indexer off it; it is not a read
    # boundary -- see ``models/index_scope.py`` for what it does not
    # cover. Written through ``services.tasks.update_task``, which
    # marks the task dirty; a Core UPDATE elsewhere would not.
    index_scope: Mapped[IndexScope] = mapped_column(
        SAEnum(IndexScope, name="index_scope", native_enum=True, create_type=False),
        nullable=False,
        server_default="org",
    )
    budget_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("budgets.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # Appointment unification (migration 0094, ADR-0008 addendum).
    # ``start_at`` + ``duration_minutes`` together turn a task into a
    # calendar appointment: fixed-time interval, no-ubiquity per
    # ``assignee_id`` enforced by a GiST EXCLUDE constraint. The two
    # are paired (CHECK constraint): both NULL = plain task / reminder,
    # both NOT NULL = appointment. ``due_date`` (date) remains the
    # legacy deadline column; appointments use ``start_at`` instead.
    start_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Recurrence spec consumed by the recurrence engine. Shape is
    # intentionally not constrained at the column level (jsonb): the
    # engine validates it. Empty / NULL = one-shot.
    recurrence: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # External-sync provenance for appointment-tasks mirrored from a
    # remote calendar (migration 0097 moved these off the legacy
    # ``events`` table). NULL on native rows; ``external_provider`` +
    # ``external_id`` form the natural ingest key under
    # ``external_subscription_id`` (UNIQUE partial index). Currently
    # only "google" is used; left as varchar(20) so other providers
    # (e.g. iCal subscriptions) can land without a schema change.
    external_provider: Mapped[str | None] = mapped_column(String(20), nullable=True)
    external_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_subscription_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
