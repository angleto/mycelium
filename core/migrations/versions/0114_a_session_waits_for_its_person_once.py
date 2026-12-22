"""A session tells its person once per wait of the person (task 8559f395).

``agent_sessions.person_acted_at``: when the person last acted on the
session, by the best evidence the server has: their prompt as the host
reports it, a message sent from the page, the session marked seen. A wait
of the person is everything the session asks between two of their acts,
and the message that tells them about it is keyed on this column instead of
``attention_since``, which moves at the end of every agent turn, background
completions and compactions included (measured on session 1f240187, 14
December 2026: 13 messages, 2 after a prompt of the person). NULL on every
session that exists when this runs: nobody recorded an act, and the
session's opening stands for it.

``agent_sessions.person_prompts_reported``: the host said, at the opening,
that it reports when the person prompted, so a prompt it sends is not
evidence by itself (a background task's notification reaches the host's
prompt hook as a prompt). False for every existing session and for every
host that does not say it, whose prompts keep counting as the person's.

Revision ID: 0114
Revises: 0113
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0114"
down_revision: str | None = "0113"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "agent_sessions",
        sa.Column("person_acted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "agent_sessions",
        sa.Column(
            "person_prompts_reported",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("agent_sessions", "person_prompts_reported")
    op.drop_column("agent_sessions", "person_acted_at")
