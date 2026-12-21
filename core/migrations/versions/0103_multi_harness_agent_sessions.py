"""Multi-harness agent sessions: widen ``agent`` check and add ``model`` (task c0010da1).

``ck_agent_sessions_agent``
    Previously restricted ``agent_sessions.agent`` to ``'claude_code'``
    (migration 0038). Widened to the closed host set ``claude_code``,
    ``codex``, ``gemini_cli``, and ``agy`` so terminal sessions observed by
    ``mycelium-hook --host <h>`` land in the same sessions table.

``agent_sessions.model``
    Nullable model identifier reported by the host's hooks (for example
    ``agy``'s ``modelName`` on ``SessionStart`` or transcript), surfaced on
    the sessions page and ``workers_list`` even before a worker joins.

No backfill is needed: existing rows are ``claude_code`` with ``model`` NULL.

Revision ID: 0103
Revises: 0102
Create Date: 2026-12-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0103"
down_revision: str | None = "0102"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_constraint("ck_agent_sessions_agent", "agent_sessions", type_="check")
    op.create_check_constraint(
        "ck_agent_sessions_agent",
        "agent_sessions",
        "agent IN ('claude_code', 'codex', 'gemini_cli', 'agy')",
    )
    op.add_column("agent_sessions", sa.Column("model", sa.String(128), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    # A session of a host the constraint below does not admit has no form left
    # to keep: it goes with the host, and its messages with it. Its workers
    # stay, joined to no session.
    op.execute("DELETE FROM agent_sessions WHERE agent <> 'claude_code'")
    op.drop_column("agent_sessions", "model")
    op.drop_constraint("ck_agent_sessions_agent", "agent_sessions", type_="check")
    op.create_check_constraint(
        "ck_agent_sessions_agent",
        "agent_sessions",
        "agent IN ('claude_code')",
    )
