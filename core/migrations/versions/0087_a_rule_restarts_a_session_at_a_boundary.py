"""A rule restarts a session at a successful boundary, in projects a person
authorized, as an experiment (docs/adr/0118).

``session_reset_projects``  a person's standing authorization, per project
                     name: the rule may restart the sessions that person
                     opens there. Workspace RLS.

``agent_session_boundaries``  one successful boundary of a session: the task
                     whose work note must carry the handoff, whether the
                     session held it, when it opened and how it ended.
                     Workspace RLS; deleted with the session.

``agent_sessions.reset_arm``  ``A`` or ``B``, assigned once by the server to a
                     session opened in an authorized project; NULL outside
                     the experiment. Every existing row is NULL.

``agent_sessions.succeeds_session_id``  the session a reset ended to start
                     this one. A partial unique index keeps it to one
                     successor per session.

``agent_session_messages.kind``  gains ``reset``, empty-bodied like ``close``.

Revision ID: 0087
Revises: 0086
Create Date: 2026-12-12
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0087"
down_revision: str | None = "0086"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"


def _rls(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{table} ON {table} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), table)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO mycelium_app")


def _kind_checks(kinds: str, empty: str) -> None:
    for name in ("kind", "body"):
        op.drop_constraint(
            op.f(f"ck_agent_session_messages_ck_agent_session_messages_{name}"),
            "agent_session_messages",
            type_="check",
        )
    op.create_check_constraint(
        op.f("ck_agent_session_messages_ck_agent_session_messages_kind"),
        "agent_session_messages",
        f"kind IN ({kinds})",
    )
    op.create_check_constraint(
        op.f("ck_agent_session_messages_ck_agent_session_messages_body"),
        "agent_session_messages",
        "(kind = 'text' AND char_length(body) BETWEEN 1 AND 8000) "
        f"OR (kind IN ({empty}) AND body = '')",
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "session_reset_projects",
        sa.Column("id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("project", sa.String(128), nullable=False),
        sa.Column(
            "authorized_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_session_reset_projects"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_session_reset_projects_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_session_reset_projects_user_id_users",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("org_id", "user_id", "project", name="uq_session_reset_projects"),
        sa.CheckConstraint(
            "char_length(project) BETWEEN 1 AND 128",
            name=op.f("ck_session_reset_projects_ck_session_reset_projects_project"),
        ),
    )
    op.create_index("ix_session_reset_projects_org_id", "session_reset_projects", ["org_id"])
    _rls("session_reset_projects")

    op.add_column("agent_sessions", sa.Column("reset_arm", sa.String(1), nullable=True))
    op.create_check_constraint(
        op.f("ck_agent_sessions_ck_agent_sessions_reset_arm"),
        "agent_sessions",
        "reset_arm IS NULL OR reset_arm IN ('A', 'B')",
    )
    op.add_column(
        "agent_sessions",
        sa.Column("succeeds_session_id", PG_UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_agent_sessions_succeeds_session_id_agent_sessions",
        "agent_sessions",
        "agent_sessions",
        ["succeeds_session_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "uq_agent_sessions_succeeds_session_id",
        "agent_sessions",
        ["succeeds_session_id"],
        unique=True,
        postgresql_where=sa.text("succeeds_session_id IS NOT NULL"),
    )

    op.create_table(
        "agent_session_boundaries",
        sa.Column("id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("session_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("task_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("held", sa.Boolean(), nullable=False),
        sa.Column("cause", sa.String(16), nullable=False),
        sa.Column("begun_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended", sa.String(8), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("message_id", PG_UUID(as_uuid=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_agent_session_boundaries"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_agent_session_boundaries_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["agent_sessions.id"],
            name="fk_agent_session_boundaries_session_id_agent_sessions",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["tasks.id"],
            name="fk_agent_session_boundaries_task_id_tasks",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["message_id"],
            ["agent_session_messages.id"],
            name="fk_agent_session_boundaries_message_id_agent_session_messages",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "cause IN ('head_moved', 'task_delivered')",
            name=op.f("ck_agent_session_boundaries_ck_agent_session_boundaries_cause"),
        ),
        sa.CheckConstraint(
            "ended IS NULL OR ended IN ('queued', 'failed', 'lapsed')",
            name=op.f("ck_agent_session_boundaries_ck_agent_session_boundaries_ended"),
        ),
        sa.CheckConstraint(
            "(ended IS NULL) = (ended_at IS NULL)",
            name=op.f("ck_agent_session_boundaries_ck_agent_session_boundaries_ended_at"),
        ),
        sa.CheckConstraint(
            "message_id IS NULL OR ended = 'queued'",
            name=op.f("ck_agent_session_boundaries_ck_agent_session_boundaries_message"),
        ),
    )
    op.create_index("ix_agent_session_boundaries_org_id", "agent_session_boundaries", ["org_id"])
    # One open boundary per session: the step reads it, and two would make
    # "which handoff" a guess.
    op.create_index(
        "uq_agent_session_boundaries_open",
        "agent_session_boundaries",
        ["session_id"],
        unique=True,
        postgresql_where=sa.text("ended IS NULL"),
    )
    _rls("agent_session_boundaries")

    _kind_checks("'text', 'close', 'reset'", "'close', 'reset'")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    # A reset has no text to keep as a message: it goes with the kind.
    op.execute("DELETE FROM agent_session_messages WHERE kind = 'reset'")
    _kind_checks("'text', 'close'", "'close'")
    for table in ("agent_session_boundaries", "session_reset_projects"):
        op.execute(f"REVOKE ALL ON TABLE {table} FROM mycelium_app")
        op.execute(f"DROP POLICY IF EXISTS owner_session_all ON {table}")
        op.execute(f"DROP POLICY IF EXISTS p_{table} ON {table}")
        op.drop_table(table)
    op.drop_index("uq_agent_sessions_succeeds_session_id", table_name="agent_sessions")
    op.drop_constraint(
        "fk_agent_sessions_succeeds_session_id_agent_sessions", "agent_sessions", type_="foreignkey"
    )
    op.drop_column("agent_sessions", "succeeds_session_id")
    op.drop_constraint(
        op.f("ck_agent_sessions_ck_agent_sessions_reset_arm"), "agent_sessions", type_="check"
    )
    op.drop_column("agent_sessions", "reset_arm")
