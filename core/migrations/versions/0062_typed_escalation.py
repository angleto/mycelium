"""A task returned to a person as a decision: the escalation, the threshold
of send-backs and the budget (task f17b0650, docs/adr/0104).

An agent loop on one task had no bound the server knew: a checker could send
the work back and an author redo it indefinitely, a task could cost any
amount, and the decision to cut a task's scope was a sentence in a workflow
description. This revision types the four ways a task comes back to a
person, and what stops the agents meanwhile.

``task_escalations``
    One row per time the task came back: the reason (rounds, budget, spec,
    scope), the proposal the agent wrote, what the server measured, who
    raised it, and the person's resolution. At most one open per task
    (partial unique index). Row-level security binds a row to its
    workspace, FORCE, like every table of tenant data.

``workflow_defs.escalate_after_failures``
    How many send-backs from a checking station since the task last came
    back escalate it. 3 by default, at least 1.

``tasks.budget_tokens`` / ``budget_credits`` / ``budget_seconds``
    What the task's possessions may cost; NULL is no limit. Nothing is
    backfilled: no task had a budget.

Revision ID: 0062
Revises: 0061
Create Date: 2026-12-07
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0062"
down_revision: str | None = "0061"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"

_T = "task_escalations"


def upgrade() -> None:
    # Adding columns with a constant default is a catalog change that queues
    # behind any open reader of the table: same budget as 0060 and 0061.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "workflow_defs",
        sa.Column(
            "escalate_after_failures", sa.Integer(), nullable=False, server_default=sa.text("3")
        ),
    )
    op.create_check_constraint(
        op.f("ck_workflow_defs_escalate_after_failures_positive"),
        "workflow_defs",
        "escalate_after_failures >= 1",
    )
    op.add_column("tasks", sa.Column("budget_tokens", sa.BigInteger(), nullable=True))
    op.add_column("tasks", sa.Column("budget_credits", sa.Numeric(14, 4), nullable=True))
    op.add_column("tasks", sa.Column("budget_seconds", sa.Integer(), nullable=True))
    op.create_check_constraint(
        op.f("ck_tasks_budget_not_negative"),
        "tasks",
        "(budget_tokens IS NULL OR budget_tokens >= 0) "
        "AND (budget_credits IS NULL OR budget_credits >= 0) "
        "AND (budget_seconds IS NULL OR budget_seconds >= 0)",
    )
    op.create_table(
        _T,
        sa.Column("id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("task_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("reason", sa.String(8), nullable=False),
        sa.Column("proposal", sa.Text(), nullable=True),
        sa.Column("detail", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("work_round", sa.Integer(), nullable=False),
        sa.Column("raised_by_identity_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("worker_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column(
            "raised_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_by_identity_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("resolution", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=f"pk_{_T}"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=f"fk_{_T}_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"], ["tasks.id"], name=f"fk_{_T}_task_id_tasks", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["raised_by_identity_id"],
            ["identities.id"],
            name=f"fk_{_T}_raised_by_identity_id_identities",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["worker_id"],
            ["agent_workers.id"],
            name=f"fk_{_T}_worker_id_agent_workers",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["resolved_by_identity_id"],
            ["identities.id"],
            name=f"fk_{_T}_resolved_by_identity_id_identities",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "reason IN ('rounds', 'budget', 'spec', 'scope')", name=f"ck_{_T}_reason_known"
        ),
        sa.CheckConstraint(
            "(resolved_at IS NULL) = (resolved_by_identity_id IS NULL) "
            "AND (resolved_at IS NULL) = (resolution IS NULL)",
            name=f"ck_{_T}_resolution_whole",
        ),
    )
    op.create_index(f"ix_{_T}_org_id", _T, ["org_id"])
    op.create_index(f"ix_{_T}_task_id_raised_at", _T, ["task_id", "raised_at"])
    op.create_index(
        "uq_task_escalations_open",
        _T,
        ["task_id"],
        unique=True,
        postgresql_where=sa.text("resolved_at IS NULL"),
    )
    op.execute(f"ALTER TABLE {_T} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_T} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{_T} ON {_T} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), _T)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {_T} TO mycelium_app")


def downgrade() -> None:
    # Dropping the columns waits behind the same readers adding them did.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_table(_T)
    op.drop_constraint(op.f("ck_tasks_budget_not_negative"), "tasks", type_="check")
    op.drop_column("tasks", "budget_seconds")
    op.drop_column("tasks", "budget_credits")
    op.drop_column("tasks", "budget_tokens")
    op.drop_constraint(
        op.f("ck_workflow_defs_escalate_after_failures_positive"), "workflow_defs", type_="check"
    )
    op.drop_column("workflow_defs", "escalate_after_failures")
