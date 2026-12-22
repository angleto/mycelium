"""Machines that start agents, and the orders to start one (task 9310046b,
docs/adr/0121, amendment of 2026-12-22).

``agent_machines``   one row per machine and credential that registered it:
                     its name, the projects it may work in by name, its
                     seats, the services it offers and when it was last heard.

``agent_orders``     one row per order: the machine, what to do, with which
                     service, model and permission mode, who wrote it, its
                     state, and the session it became. Deleted with its
                     machine, and by the sweep with the messages of its
                     session.

Both under workspace RLS. Who reads an order's instruction is decided by
``services.agent_orders``: the row is the workspace's, the words are not.

Revision ID: 0121
Revises: 0120
Create Date: 2026-12-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0121"
down_revision: str | None = "0120"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"


def _id(name: str, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, PG_UUID(as_uuid=True), nullable=nullable)


def _at(name: str, *, default: bool = False) -> sa.Column[object]:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        server_default=sa.text("now()") if default else None,
        nullable=False,
    )


def _fk(table: str, column: str, other: str, ondelete: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [column], [f"{other}.id"], name=f"fk_{table}_{column}_{other}", ondelete=ondelete
    )


def _guard(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{table} ON {table} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), table)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO mycelium_app")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "agent_machines",
        _id("id"),
        _id("org_id"),
        _id("user_id"),
        _id("token_id"),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("projects", ARRAY(sa.String(128)), nullable=False),
        sa.Column("seats", sa.Integer(), nullable=False),
        sa.Column("services", JSONB(), nullable=False),
        _at("heard_at"),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        _at("created_at", default=True),
        _at("updated_at", default=True),
        sa.PrimaryKeyConstraint("id", name="pk_agent_machines"),
        _fk("agent_machines", "org_id", "organizations", "CASCADE"),
        _fk("agent_machines", "user_id", "users", "CASCADE"),
        sa.UniqueConstraint("org_id", "token_id", "name", name="uq_agent_machines_token_name"),
        sa.CheckConstraint("seats BETWEEN 1 AND 64", name="ck_agent_machines_seats"),
    )
    _guard("agent_machines")
    op.create_table(
        "agent_orders",
        _id("id"),
        _id("org_id"),
        _id("machine_id"),
        _id("author_user_id"),
        sa.Column("project", sa.String(128), nullable=False),
        _id("task_id", nullable=True),
        sa.Column("instruction", sa.Text(), nullable=True),
        sa.Column("service", sa.String(32), nullable=False),
        sa.Column("model", sa.String(128), nullable=True),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("worktree", sa.Boolean(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        _at("state_since"),
        sa.Column("reason", sa.String(32), nullable=True),
        sa.Column("stop_asked", sa.Boolean(), server_default=sa.false(), nullable=False),
        _id("session_id", nullable=True),
        _at("created_at", default=True),
        _at("updated_at", default=True),
        sa.PrimaryKeyConstraint("id", name="pk_agent_orders"),
        _fk("agent_orders", "org_id", "organizations", "CASCADE"),
        _fk("agent_orders", "machine_id", "agent_machines", "CASCADE"),
        _fk("agent_orders", "author_user_id", "users", "CASCADE"),
        _fk("agent_orders", "task_id", "tasks", "SET NULL"),
        _fk("agent_orders", "session_id", "agent_sessions", "SET NULL"),
        sa.CheckConstraint(
            "state IN ('queued', 'claimed', 'started', 'refused', 'failed', 'withdrawn')",
            name="ck_agent_orders_state",
        ),
        sa.CheckConstraint(
            "mode IN ('read_only', 'ask', 'edit', 'never_ask')", name="ck_agent_orders_mode"
        ),
        sa.CheckConstraint(
            "reason IN ('project_not_allowed', 'service_not_allowed', 'mode_not_allowed', "
            "'no_free_seat', 'folder_in_use', 'worktree_failed', 'service_not_found', "
            "'service_not_signed_in', 'service_failed')",
            name="ck_agent_orders_reason",
        ),
        sa.CheckConstraint(
            "service ~ '^[a-z0-9][a-z0-9_-]{0,31}$'", name="ck_agent_orders_service"
        ),
        sa.CheckConstraint(
            "char_length(instruction) BETWEEN 1 AND 8000", name="ck_agent_orders_instruction"
        ),
    )
    op.create_index("ix_agent_orders_machine", "agent_orders", ["machine_id", "created_at"])
    op.create_index("ix_agent_orders_org", "agent_orders", ["org_id", "created_at"])
    _guard("agent_orders")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_table("agent_orders")
    op.drop_table("agent_machines")
