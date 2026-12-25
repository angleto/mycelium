"""Configurable workflow (FR-6): per-Org definitions with states and
transitions; a project can override the default. The portable form of
one of these definitions is docs/adr/0052."""

from __future__ import annotations

import enum
import uuid

from sqlalchemy import CheckConstraint, ForeignKey, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import (
    Base,
    OrgScopedMixin,
    TimestampMixin,
    UUIDPKMixin,
    VersionMixin,
)


class CloseEvidence(enum.StrEnum):
    """What a model names, beyond the check itself, to enter a state that
    closes the work (migration 0060, ``task_leases.assert_may_close``).

    ``check``: nothing more; the closer is a worker that did not author the
    work of this round, and that is the evidence.
    ``duplicate_of``: the task this one duplicates, which must exist in the
    workspace and be another task.
    ``person_decision``: a comment a person wrote with their own hand, the
    decision that the work is not to be done. Abandoning the whole scope is
    the person's to decide, so a model carries it out only on a written one.

    A person entering the state is asked for none of them."""

    check = "check"
    duplicate_of = "duplicate_of"
    person_decision = "person_decision"


#: The most send-backs a workflow may ask for before a task comes back to a
#: person. Past it a threshold is no bound a person would notice, and the
#: theorem on how long agents work with no person counts on there being one
#: (theory/README.md, the escalation slice).
ESCALATE_AFTER_FAILURES_MAX = 100


class WorkflowDefinition(UUIDPKMixin, OrgScopedMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "workflow_defs"
    __table_args__ = (
        UniqueConstraint("org_id", "name"),
        CheckConstraint(
            f"escalate_after_failures BETWEEN 1 AND {ESCALATE_AFTER_FAILURES_MAX}",
            name="escalate_after_failures_range",
        ),
        CheckConstraint(
            "escalation_at_risk_hours >= 1 AND escalation_overdue_hours > escalation_at_risk_hours",
            name="escalation_deadlines_ordered",
        ),
    )

    name: Mapped[str] = mapped_column(String(120), nullable=False)
    is_default: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    # Free-form description (added in migration 0065). Read by the
    # SPA's workflow editor and surfaced to MCP agents so they can
    # reason about a task's workflow without inferring from name.
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # How many times the work of one task may be sent back from a checking
    # station before the task comes back to a person (migration 0062,
    # ``escalations.after_check``). Typed here rather than written in a
    # prompt: the server counts, not the agent.
    escalate_after_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("3")
    )
    # How long an escalation of a task of this workflow may stay open before
    # its person is told it is at risk, and then that it is overdue
    # (migration 0090, ``decision_deadlines``). A deadline only notifies: it
    # never resolves the decision.
    escalation_at_risk_hours: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("24")
    )
    escalation_overdue_hours: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("72")
    )


class WorkflowState(UUIDPKMixin, OrgScopedMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "workflow_states"
    __table_args__ = (
        UniqueConstraint("workflow_id", "name"),
        # Migration 0030: a station that ends the work would let the close
        # accept a handoff into the very state it is entering.
        CheckConstraint(
            "NOT (checks_work AND (is_terminal OR closes_work))", name="checks_work_not_ending"
        ),
        CheckConstraint(
            "close_evidence IN ('check', 'duplicate_of', 'person_decision')",
            name="close_evidence_known",
        ),
        # Migration 0088: a task is born not started, and a state where it
        # waits for its start never ends the work (theory, AWAITS_NEVER_CLOSES).
        CheckConstraint("NOT is_initial OR awaits_start", name="initial_awaits_start"),
        CheckConstraint("NOT (awaits_start AND closes_work)", name="awaiting_never_closes"),
    )

    workflow_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workflow_defs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    ord: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    is_initial: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    is_terminal: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    # A task in this state has not been started yet (migration 0088,
    # docs/adr/0113). What the readiness gate reads, never ``is_initial``,
    # which says only where a task is born: the pull applies the gate when it
    # pulls from such a state, ``set_state`` refuses a model that moves a
    # held-back task out of one into work, and a start-to-start predecessor
    # counts as started once it is in none. The initial state always is one.
    awaits_start: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    # Entering this state ends the work (migration 0029): a model enters it
    # only from a checking station, as a worker that did not author the
    # round, and with what ``close_evidence`` asks (``task_leases.
    # assert_may_close``). Not the same as terminal: a workflow may end the
    # work in a state that is not final, and a final state may end nothing.
    closes_work: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    # A checking station (migration 0030): the only state a model closes
    # work from, and a lease held in it is a check, not authorship
    # (``authorship.round_author``). Never terminal and never closing; the
    # workflow says which state it is, the schema does not guess from a name.
    checks_work: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    # What a model names to enter this state when it closes the work
    # (``CloseEvidence``, migration 0060). Read only when ``closes_work``.
    close_evidence: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'check'")
    )
    # UI hint: hidden columns are skipped in the kanban view by default
    # (the SPA reveals them with a "Show hidden" toggle). Storage-level
    # boolean only — the scheduler / dispatch / transitions don't read it,
    # tasks in a hidden state are still in the workflow normally.
    is_hidden: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    # Free-form description (added in migration 0065). The MCP layer
    # surfaces this on list_tasks / state-info tools so an agent knows
    # what "in_review" or "blocked" means for THIS workflow without
    # guessing from the state name.
    description: Mapped[str | None] = mapped_column(Text, nullable=True)


class WorkflowTransition(UUIDPKMixin, OrgScopedMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "workflow_transitions"
    __table_args__ = (UniqueConstraint("workflow_id", "from_state_id", "to_state_id"),)

    workflow_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workflow_defs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    from_state_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workflow_states.id", ondelete="CASCADE"),
        nullable=False,
    )
    to_state_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workflow_states.id", ondelete="CASCADE"),
        nullable=False,
    )
