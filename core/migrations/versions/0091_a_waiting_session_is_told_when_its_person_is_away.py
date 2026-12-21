"""A waiting session is told to its person when they are away, as they
chose (task 1aa26d26, docs/adr/0104 amendment of 13 December 2026).

``agent_sessions.person_idle_at``  when the host said its person has not
                     touched the session since its current wait began
                     (Claude Code's ``idle_prompt``, about a minute after a
                     turn ends with nothing typed). Cleared when the
                     attention changes, so it always belongs to the wait
                     the row shows. Never set on a working session.

``session_alert_prefs``  one row per person and workspace: which waiting
                     sessions are told to them, ``all``, ``blocked`` (only
                     those that cannot go on) or ``none``. No row is
                     ``all``. Workspace RLS.

``agent_session_mutes``  one row per person and session the person
                     silenced: nothing about that session is told to them
                     until they lift it or the session closes. Workspace
                     RLS.

Revision ID: 0091
Revises: 0090
Create Date: 2026-12-13
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0091"
down_revision: str | None = "0090"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"


def _rls(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{table} ON {table} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), table)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO mycelium_app")


def _fk(table: str, column: str, target: str, ondelete: str = "CASCADE") -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [column], [f"{target}.id"], name=f"fk_{table}_{column}_{target}", ondelete=ondelete
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "agent_sessions",
        sa.Column("person_idle_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_agent_sessions_person_idle_waits"),
        "agent_sessions",
        "person_idle_at IS NULL OR attention <> 'working'",
    )
    op.create_table(
        "session_alert_prefs",
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("level", sa.String(16), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("org_id", "user_id", name="pk_session_alert_prefs"),
        sa.CheckConstraint(
            "level IN ('all', 'blocked', 'none')", name=op.f("ck_session_alert_prefs_level")
        ),
        _fk("session_alert_prefs", "org_id", "organizations"),
        _fk("session_alert_prefs", "user_id", "users"),
    )
    _rls("session_alert_prefs")
    op.create_table(
        "agent_session_mutes",
        sa.Column("session_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("muted_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("session_id", "user_id", name="pk_agent_session_mutes"),
        _fk("agent_session_mutes", "session_id", "agent_sessions"),
        _fk("agent_session_mutes", "user_id", "users"),
        _fk("agent_session_mutes", "org_id", "organizations"),
    )
    op.create_index(op.f("ix_agent_session_mutes_org_id"), "agent_session_mutes", ["org_id"])
    _rls("agent_session_mutes")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_table("agent_session_mutes")
    op.drop_table("session_alert_prefs")
    op.drop_constraint(op.f("ck_agent_sessions_person_idle_waits"), "agent_sessions", type_="check")
    op.drop_column("agent_sessions", "person_idle_at")
