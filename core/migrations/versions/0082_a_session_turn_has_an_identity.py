"""A session's last exchange names its turn (docs/adr/0079, amendment of
2026-12-08, the turn's identity).

``agent_session_exchanges.turn_key``  the key the host gave the turn with its
                     prompt (Claude Code's ``prompt_id``, which it passes
                     to both ``UserPromptSubmit`` and ``Stop``). An answer
                     naming a key is stored only when it is the stored
                     turn's, so the late answer of one turn is never shown
                     as the answer of the next. Nullable: a turn begun by a
                     message from the page or by a host that names no turn
                     has none. Existing rows keep none.

``agent_session_exchanges.prompts_unanswered``  for a turn with no key, how
                     many prompts without a key arrived since the last
                     answer, stopped at 2. An answer without a key is stored
                     only when it is 1. Existing rows start at 0, so the
                     first keyless answer after the upgrade, if its prompt
                     came before it, is not stored.

Both are metadata-only changes (nullable, or a constant default): no table
rewrite.

Revision ID: 0082
Revises: 0081
Create Date: 2026-12-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0082"
down_revision: str | None = "0081"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "agent_session_exchanges", sa.Column("turn_key", sa.String(length=64), nullable=True)
    )
    op.add_column(
        "agent_session_exchanges",
        sa.Column("prompts_unanswered", sa.SmallInteger(), nullable=False, server_default="0"),
    )
    op.create_check_constraint(
        op.f("ck_agent_session_exchanges_prompts_unanswered"),
        "agent_session_exchanges",
        "prompts_unanswered BETWEEN 0 AND 2",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_constraint(
        op.f("ck_agent_session_exchanges_prompts_unanswered"),
        "agent_session_exchanges",
        type_="check",
    )
    op.drop_column("agent_session_exchanges", "prompts_unanswered")
    op.drop_column("agent_session_exchanges", "turn_key")
