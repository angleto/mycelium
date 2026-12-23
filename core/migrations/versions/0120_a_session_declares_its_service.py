"""A session declares the service that runs it (task 693520a9, docs/adr/0121).

``ck_agent_sessions_agent``
    Was the closed list of hosts (migration 0103). Becomes the form of a key:
    which services exist is said by whoever opens the session, so a new one
    needs no migration. ``unknown`` stays reserved for a worker that joined
    no session.

``agent_sessions.agent_name``, ``agent_sessions.capabilities``
    The name a person reads and the capabilities, as declared at the opening.
    NULL: not declared. The rows of the hosts this server had a table for are
    filled with what that table said, so no row loses its name or its gaps.
    The values of ``capabilities`` stay a closed set.

``agent_sessions.reported_by``
    ``hooks`` or ``orchestrator``: who reports the session, and whose list of
    live sessions may close it. Every existing row is reported by hooks.

Downgrade deletes the sessions of services the old list does not admit, as
0103 does for its own.

Revision ID: 0120
Revises: 0119
Create Date: 2026-12-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "0120"
down_revision: str | None = "0119"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_T = "agent_sessions"
_OLD = "agent IN ('claude_code', 'codex', 'gemini_cli', 'agy')"

#: What the server's own table said of each host at this revision.
_KNOWN: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "claude_code",
        "Claude Code",
        (
            "live_registry",
            "lifecycle_events",
            "context_injection",
            "wake",
            "usage_export",
            "hub_session_id",
        ),
    ),
    ("codex", "Codex", ("lifecycle_events", "context_injection", "usage_export")),
    (
        "gemini_cli",
        "Gemini CLI",
        ("lifecycle_events", "context_injection", "usage_export", "hub_session_id"),
    ),
    ("agy", "Antigravity (agy)", ("lifecycle_events", "context_injection", "usage_export")),
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(_T, sa.Column("agent_name", sa.String(64), nullable=True))
    op.add_column(_T, sa.Column("capabilities", ARRAY(sa.String(32)), nullable=True))
    op.add_column(
        _T,
        sa.Column("reported_by", sa.String(16), nullable=False, server_default=sa.text("'hooks'")),
    )
    rows = sa.table(
        _T,
        sa.column("agent", sa.String),
        sa.column("agent_name", sa.String),
        sa.column("capabilities", ARRAY(sa.String(32))),
    )
    for key, name, capabilities in _KNOWN:
        op.execute(
            sa.update(rows)
            .where(rows.c.agent == key)
            .values(agent_name=name, capabilities=list(capabilities))
        )
    op.drop_constraint("ck_agent_sessions_agent", _T, type_="check")
    op.create_check_constraint(
        "ck_agent_sessions_agent",
        _T,
        "agent ~ '^[a-z0-9][a-z0-9_-]{0,31}$' AND agent <> 'unknown'",
    )
    op.create_check_constraint(
        "ck_agent_sessions_capabilities",
        _T,
        "capabilities <@ ARRAY['live_registry', 'lifecycle_events', 'context_injection', "
        "'wake', 'usage_export', 'hub_session_id', 'resume', 'permission_prompts', "
        "'messages_in_turn']::varchar[]",
    )
    op.create_check_constraint(
        "ck_agent_sessions_reported_by", _T, "reported_by IN ('hooks', 'orchestrator')"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(f"DELETE FROM {_T} WHERE NOT ({_OLD})")
    for name in ("agent", "capabilities", "reported_by"):
        op.drop_constraint(f"ck_agent_sessions_{name}", _T, type_="check")
    op.create_check_constraint("ck_agent_sessions_agent", _T, _OLD)
    for column in ("reported_by", "capabilities", "agent_name"):
        op.drop_column(_T, column)
