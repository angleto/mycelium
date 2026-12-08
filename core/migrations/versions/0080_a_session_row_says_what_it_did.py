"""A session row says what was asked, what was answered, and whether the
person has seen it; a person closes a session through its inbox
(docs/adr/0079, amendment of 2026-12-08; docs/adr/0078, amendment of the
same day).

``agent_session_exchanges``  one row per session: the last prompt, the last
                     answer, when the turn began and when it was answered.
                     Overwritten at every turn, deleted when the session
                     closes. Workspace RLS.

``agent_session_seen``  one row per person and session: when that person last
                     marked the session's turn as seen. Workspace RLS.

``ix_*_worker_*``    what a session touched in its last turn is read by the
                     worker and the time of each act (task_moves, task_leases
                     taken and given back, task_verifications,
                     task_escalations): one index per branch, so the read is
                     bounded by the session's acts, not by the workspace's
                     history. Measured on 2026-12-09 with 10 000 moves in one
                     workspace: 2.9 ms reading all of them through the org
                     index, 0.11 ms through (worker_id, moved_at); the page
                     reads it every 15 s per open tab.

``agent_session_messages.kind``  ``text`` or ``close``. A close carries no
                     body; the body check is rewritten so a text message
                     still needs one. Every existing row is ``text``. The
                     check names are the ones 0041 produced, with the table
                     prefix the naming convention adds to a name that
                     already had it, so the model and the database agree.

Revision ID: 0080
Revises: 0077 (to be re-pointed to 0079 at its merge)
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0080"
# TEMPORARY: 0079 belongs to a branch not merged yet (task 06283377); this
# hangs off 0077 until it is, and is re-pointed to "0079" at the merge.
down_revision: str | None = "0077"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"


_WORKER_INDEXES: tuple[tuple[str, str, list[str], str | None], ...] = (
    (
        "ix_task_moves_worker_moved_at",
        "task_moves",
        ["worker_id", "moved_at"],
        "worker_id IS NOT NULL",
    ),
    (
        "ix_task_leases_holder_acquired_at",
        "task_leases",
        ["holder_worker_id", "acquired_at"],
        "holder_worker_id IS NOT NULL",
    ),
    (
        "ix_task_leases_holder_released_at",
        "task_leases",
        ["holder_worker_id", "released_at"],
        "holder_worker_id IS NOT NULL AND released_at IS NOT NULL",
    ),
    (
        "ix_task_verifications_worker_recorded_at",
        "task_verifications",
        ["worker_id", "recorded_at"],
        "worker_id IS NOT NULL",
    ),
    (
        "ix_task_escalations_worker_raised_at",
        "task_escalations",
        ["worker_id", "raised_at"],
        "worker_id IS NOT NULL",
    ),
)


def _rls(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{table} ON {table} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), table)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO mycelium_app")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "agent_session_exchanges",
        sa.Column("session_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("turn_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=True),
        sa.Column("reply", sa.Text(), nullable=True),
        sa.Column("reply_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("session_id", name="pk_agent_session_exchanges"),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["agent_sessions.id"],
            name="fk_agent_session_exchanges_session_id_agent_sessions",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_agent_session_exchanges_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "prompt IS NULL OR char_length(prompt) <= 4000",
            name="ck_agent_session_exchanges_prompt",
        ),
        sa.CheckConstraint(
            "reply IS NULL OR char_length(reply) <= 16000",
            name="ck_agent_session_exchanges_reply",
        ),
    )
    _rls("agent_session_exchanges")

    op.create_table(
        "agent_session_seen",
        sa.Column("session_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("session_id", "user_id", name="pk_agent_session_seen"),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["agent_sessions.id"],
            name="fk_agent_session_seen_session_id_agent_sessions",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_agent_session_seen_user_id_users",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_agent_session_seen_org_id_organizations",
            ondelete="CASCADE",
        ),
    )
    _rls("agent_session_seen")

    for name, table, cols, where in _WORKER_INDEXES:
        op.create_index(name, table, cols, postgresql_where=sa.text(where) if where else None)

    op.add_column(
        "agent_session_messages",
        sa.Column("kind", sa.String(8), nullable=False, server_default=sa.text("'text'")),
    )
    op.create_check_constraint(
        op.f("ck_agent_session_messages_ck_agent_session_messages_kind"),
        "agent_session_messages",
        "kind IN ('text', 'close')",
    )
    op.drop_constraint(
        op.f("ck_agent_session_messages_ck_agent_session_messages_body"),
        "agent_session_messages",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_agent_session_messages_ck_agent_session_messages_body"),
        "agent_session_messages",
        "(kind = 'text' AND char_length(body) BETWEEN 1 AND 8000) "
        "OR (kind = 'close' AND body = '')",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    # A close request has no text to keep as a message: it goes with the kind.
    op.execute("DELETE FROM agent_session_messages WHERE kind = 'close'")
    op.drop_constraint(
        op.f("ck_agent_session_messages_ck_agent_session_messages_body"),
        "agent_session_messages",
        type_="check",
    )
    op.create_check_constraint(
        op.f("ck_agent_session_messages_ck_agent_session_messages_body"),
        "agent_session_messages",
        "char_length(body) BETWEEN 1 AND 8000",
    )
    op.drop_constraint(
        op.f("ck_agent_session_messages_ck_agent_session_messages_kind"),
        "agent_session_messages",
        type_="check",
    )
    op.drop_column("agent_session_messages", "kind")
    for name, table, _cols, _where in _WORKER_INDEXES:
        op.drop_index(name, table_name=table)
    for table in ("agent_session_seen", "agent_session_exchanges"):
        op.execute(f"REVOKE ALL ON TABLE {table} FROM mycelium_app")
        op.execute(f"DROP POLICY IF EXISTS owner_session_all ON {table}")
        op.execute(f"DROP POLICY IF EXISTS p_{table} ON {table}")
        op.drop_table(table)
