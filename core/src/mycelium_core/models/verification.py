"""The record of a verification: one row each time work leaves a checking
station closed or sent back (migration 0061, docs/adr/0103).

Who checked (the caller's class, its identity, its worker and the model the
worker declared), whose work it was (the authors of the round, as the close
guard reads them), what came of it, what the checker says it ran (the commit
it checked, the acceptance commands with their exit codes), why it failed
when it did, and what the check cost. A reopen of work a verification closed
is written onto that verification (``reopened_at``), which is what makes the
rate of escaped defects a query over these rows rather than an estimate
(``services.verifications.escape_rates``).

Not a history of the task: a move that neither leaves a station nor closes
from one writes nothing here.
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Integer, Numeric, String
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, OrgScopedMixin, UUIDPKMixin


class VerificationOutcome(enum.StrEnum):
    """What came of a check, named after the Default workflow's states and
    decided from the flags of the state the task entered, never its name
    (``services.verifications.outcome_of``).

    ``done``, ``duplicated`` and ``wontfix`` close the work: the closing
    state asks for the check, for the original, or for a person's decision
    (``workflow_states.close_evidence``). ``todo`` sends it back to be
    worked again."""

    done = "done"
    todo = "todo"
    wontfix = "wontfix"
    duplicated = "duplicated"


#: The outcomes that close the work: the ones a reopen can prove wrong.
CLOSING_OUTCOMES: frozenset[VerificationOutcome] = frozenset(
    {VerificationOutcome.done, VerificationOutcome.duplicated, VerificationOutcome.wontfix}
)


class FailureCause(enum.StrEnum):
    """Why a check failed, as the checker classifies it.

    ``spec``: the acceptance is ambiguous or contradicts itself, so no
    implementation could pass it; a person has to decide what was meant.
    ``implementation``: the work does not do what the acceptance asks.
    ``gate``: a gate the work has to pass (tests, types, lint) fails.
    ``tool``: the check could not run (an instrument, a service, the
    environment), which says nothing about the work.
    ``realigned``: not a checker's: the server's, when a change of the
    task's workflow took it out of a checking station without closing it
    (``tasks.realign_state``). It counts as a send-back, so leaving a
    station that way does not escape the threshold (eighth verification of
    task f17b0650). No checker reports it."""

    spec = "spec"
    implementation = "implementation"
    gate = "gate"
    tool = "tool"
    realigned = "realigned"


class Verification(UUIDPKMixin, OrgScopedMixin, Base):
    __tablename__ = "task_verifications"
    __table_args__ = (
        CheckConstraint(
            "outcome IN ('done', 'todo', 'wontfix', 'duplicated')",
            name="outcome_known",
        ),
        CheckConstraint(
            "cause IS NULL OR cause IN ('spec', 'implementation', 'gate', 'tool', 'realigned')",
            name="cause_known",
        ),
        # A cause is the reason a check failed; a close has none.
        CheckConstraint("cause IS NULL OR outcome = 'todo'", name="cause_only_on_failure"),
        CheckConstraint(
            "checker_class IN ('person', 'model', 'system')", name="checker_class_known"
        ),
        CheckConstraint(
            "reopen_cause IS NULL OR reopen_cause IN ('reopen', 'reconfiguration')",
            name="reopen_cause_known",
        ),
        CheckConstraint("(reopened_at IS NULL) = (reopen_cause IS NULL)", name="reopen_whole"),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    # The task's round when it was checked (``tasks.work_round``).
    work_round: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    # The station it left and the state it entered, as ids: a state renamed
    # later does not rewrite what was checked. SET NULL so a state deleted
    # with its workflow leaves the record readable.
    from_state_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("workflow_states.id", ondelete="SET NULL"), nullable=True
    )
    into_state_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("workflow_states.id", ondelete="SET NULL"), nullable=True
    )

    # Who checked. ``checker_class`` is the caller's class as the close
    # guard reads it (``services.caller``): a person, a model (an agent or a
    # turn a model wrote), or the system.
    checker_class: Mapped[str] = mapped_column(String(8), nullable=False)
    checker_identity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("identities.id", ondelete="SET NULL"), nullable=True
    )
    worker_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("agent_workers.id", ondelete="SET NULL"), nullable=True
    )
    # Copied from the worker when the row is written, so the record reads
    # the same after the worker is gone.
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    provider: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Whose work it was: the authors of the round (``task_leases.round_
    # author``) and the models they declared, an empty entry for one that
    # declared none. Copied, for the same reason.
    author_worker_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(PG_UUID(as_uuid=True)), nullable=False, server_default=sql_text("'{}'")
    )
    author_models: Mapped[list[str]] = mapped_column(
        ARRAY(String(128)), nullable=False, server_default=sql_text("'{}'")
    )
    # False when a model whose principal nobody could name worked in the
    # round: its work cannot be told apart from anybody's, so the record
    # lists no author rather than every worker (migration 0063).
    authors_known: Mapped[bool] = mapped_column(
        nullable=False, default=True, server_default=sql_text("true")
    )

    # What the checker says it checked and ran. Reported, not observed.
    sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # ``[{"command": str, "exit_code": int}]``, in the order they ran.
    commands: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=sql_text("'[]'::jsonb")
    )
    # The two lists of the verdict (migration 0104, docs/adr/0124). The
    # outcome of each assertion of the contract the check read:
    # ``[{number, kind, outcome, command, exit_code, checked_count, note}]``,
    # the outcome of a command assertion read by the server from its exit
    # code. The attacks: ``[{kind, command, expected_exit, exit_code,
    # checked_count, clean, note}]``, each passing only on the exit code it
    # declared.
    assertions: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=sql_text("'[]'::jsonb")
    )
    attacks: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=sql_text("'[]'::jsonb")
    )
    # The tests of the base commit, rerun on the delivered code.
    base_tests: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # The paths the round's diff changed, from the base commit to ``sha``,
    # and the judgment of each that is a test, a gate or the configuration
    # of a measurement: ``[{path, verdict, reason}]``.
    changed_paths: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    criteria: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=sql_text("'[]'::jsonb")
    )
    # The commitment the check ended and the revision of the contract it
    # read.
    commitment_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("task_commitments.id", ondelete="SET NULL"), nullable=True
    )
    contract_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cause: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # The person's decision a ``wontfix`` close carried out
    # (``person_decisions``): the decision is the evidence, so the record
    # keeps which one (eighth verification of task b871a510).
    decision_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("person_decisions.id", ondelete="SET NULL"), nullable=True
    )

    # The cost of the check: what the checker reported on its possession of
    # the task, and how long the server saw it held. NULL where there was no
    # possession (a person moving the task) or nothing was reported.
    cost_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cost_credits: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    held_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)

    recorded_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sql_text("now()")
    )
    # Set when the task is reopened out of the state this verification
    # closed it into: the check let a defect through, or the decision it
    # carried out was taken back. Only on a closing outcome.
    reopened_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reopened_by_identity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("identities.id", ondelete="SET NULL"), nullable=True
    )
    # Why the work came back: ``reopen``, the work itself; or
    # ``reconfiguration``, a person changed the workflow and the task was
    # realigned out of a state that ended the work. The second is recorded,
    # and the rate of escaped defects leaves it out (``escape_rates``).
    reopen_cause: Mapped[str | None] = mapped_column(String(16), nullable=True)
