"""The record of a verification, the model behind a worker, and the cost of
a possession (task 17559804, docs/adr/0103).

Whether one adversarial checker that did not do the work is enough is
measured rather than assumed: as the share of the work a check closed that
is reopened afterwards, per configuration of the check. Nothing recorded the
check before this revision beyond one audit row, and nothing recorded which
model a session ran on: on 2.6 ``agent_workers`` held who opened it, its
label, its session, its retry key and its dates.

``agent_workers.model`` / ``agent_workers.provider``
    What the session says it runs on. Declared, not proven: nothing behind a
    credential tells the server which model answers. NULL for every worker
    opened before this revision, and counted apart, never guessed.

``task_leases.cost_tokens`` / ``task_leases.cost_credits``
    What the holder reports its possession cost, on the move that ends it.
    The time held the server already has.

``task_verifications``
    One row per check that ended: the task left a checking station for a
    state that is not one, closing the work or sending it back. Who checked
    (class, identity, worker, model and provider copied from the worker),
    whose work it was (the authors of the round and their models, copied),
    the outcome, the commit and the acceptance commands with exit codes the
    checker reports, the cause of a failure in a closed set, the cost, and
    the reopen of what it closed (``reopened_at``). The copies are on
    purpose: the record has to read the same after a worker is gone.
    Row-level security binds a row to its workspace, FORCE, like every table
    of tenant data. Nothing is backfilled: no check before this revision
    recorded what the row asks for, and a row made up from the audit log
    would be the estimate the record exists to replace.

Revision ID: 0061
Revises: 0060
Create Date: 2026-12-07
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0061"
down_revision: str | None = "0060"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"

_T = "task_verifications"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("agent_workers", sa.Column("model", sa.String(128), nullable=True))
    op.add_column("agent_workers", sa.Column("provider", sa.String(64), nullable=True))
    op.add_column("task_leases", sa.Column("cost_tokens", sa.BigInteger(), nullable=True))
    op.add_column("task_leases", sa.Column("cost_credits", sa.Numeric(14, 4), nullable=True))
    op.create_table(
        _T,
        sa.Column("id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("task_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("work_round", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("from_state_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("into_state_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("checker_class", sa.String(8), nullable=False),
        sa.Column("checker_identity_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("worker_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("model", sa.String(128), nullable=True),
        sa.Column("provider", sa.String(64), nullable=True),
        sa.Column(
            "author_worker_ids",
            ARRAY(PG_UUID(as_uuid=True)),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column(
            "author_models", ARRAY(sa.String(128)), nullable=False, server_default=sa.text("'{}'")
        ),
        sa.Column("sha", sa.String(64), nullable=True),
        sa.Column("commands", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("cause", sa.String(16), nullable=True),
        sa.Column("cost_tokens", sa.BigInteger(), nullable=True),
        sa.Column("cost_credits", sa.Numeric(14, 4), nullable=True),
        sa.Column("held_seconds", sa.Integer(), nullable=True),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("reopened_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reopened_by_identity_id", PG_UUID(as_uuid=True), nullable=True),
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
            ["from_state_id"],
            ["workflow_states.id"],
            name=f"fk_{_T}_from_state_id_workflow_states",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["into_state_id"],
            ["workflow_states.id"],
            name=f"fk_{_T}_into_state_id_workflow_states",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["checker_identity_id"],
            ["identities.id"],
            name=f"fk_{_T}_checker_identity_id_identities",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["worker_id"],
            ["agent_workers.id"],
            name=f"fk_{_T}_worker_id_agent_workers",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["reopened_by_identity_id"],
            ["identities.id"],
            name=f"fk_{_T}_reopened_by_identity_id_identities",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "outcome IN ('done', 'todo', 'wontfix', 'duplicated')",
            name=f"ck_{_T}_outcome_known",
        ),
        sa.CheckConstraint(
            "cause IS NULL OR cause IN ('spec', 'implementation', 'gate', 'tool', 'realigned')",
            name=f"ck_{_T}_cause_known",
        ),
        sa.CheckConstraint(
            "cause IS NULL OR outcome = 'todo'", name=f"ck_{_T}_cause_only_on_failure"
        ),
        sa.CheckConstraint(
            "checker_class IN ('person', 'model', 'system')", name=f"ck_{_T}_checker_class_known"
        ),
    )
    op.create_index(f"ix_{_T}_org_id", _T, ["org_id"])
    op.create_index(f"ix_{_T}_task_id_recorded_at", _T, ["task_id", "recorded_at"])
    op.execute(f"ALTER TABLE {_T} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_T} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{_T} ON {_T} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), _T)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {_T} TO mycelium_app")


def downgrade() -> None:
    # Dropping the columns waits behind the same readers adding them did.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_table(_T)
    op.drop_column("task_leases", "cost_credits")
    op.drop_column("task_leases", "cost_tokens")
    op.drop_column("agent_workers", "provider")
    op.drop_column("agent_workers", "model")
