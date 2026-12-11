"""A session's last exchange names the page message that began it, until the
host reports that message as its own prompt (docs/adr/0079, amendment of
2026-12-08, a host that names no turn).

``agent_session_exchanges.delivered_message_id``  the message written on the
                     page whose delivery began the stored turn. The host's
                     prompt hook fires for that text too, and a host that
                     names no turn reports it without a key: this column is
                     how the server knows that report is the same turn, not
                     a second prompt crossing the first. Cleared when the
                     host's report arrives, so a later prompt with the same
                     text is a turn of its own. Nullable, and set to null
                     when the message is deleted; existing rows keep none.

A metadata-only change (a nullable column) and a foreign key validated
against a table of one row per open session.

Revision ID: 0084
Revises: 0083
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0084"
down_revision: str | None = "0083"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Named here and on the model: the naming convention's name for it is 70
#: characters, past the 63 PostgreSQL keeps.
_FK = "fk_agent_session_exchanges_delivered_message"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "agent_session_exchanges",
        sa.Column("delivered_message_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        _FK,
        "agent_session_exchanges",
        "agent_session_messages",
        ["delivered_message_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_constraint(
        _FK,
        "agent_session_exchanges",
        type_="foreignkey",
    )
    op.drop_column("agent_session_exchanges", "delivered_message_id")
