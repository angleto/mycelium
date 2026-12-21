"""A message retried is one message, and a task started reaches the source.

``user_report_messages.idempotency_key``
    The key another installation gives a message, unique in its report. Its
    outbox sends again whatever it got no answer to, and two sendings of one
    message under two tokens were two messages, with nothing in the answer to
    tell the sender so.

``report_feed_task`` on ``actual_start``
    A report whose task was started reads as being worked on. The trigger
    that tells the source watched the state and the bin only, and starting a
    timer sets the start without a move, so the source never heard of it.
    Fires when the task passes between started and not started, not at every
    correction of the instant.

Revision ID: 0112
Revises: 0111
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0112"
down_revision: str | None = "0111"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ON_TASK = """
CREATE TRIGGER report_feed_task AFTER UPDATE OF state_id, deleted_at, actual_start ON tasks
    FOR EACH ROW
    WHEN (OLD.state_id IS DISTINCT FROM NEW.state_id
          OR OLD.deleted_at IS DISTINCT FROM NEW.deleted_at
          OR (OLD.actual_start IS NULL) <> (NEW.actual_start IS NULL))
    EXECUTE FUNCTION report_feed_on_task()
"""

# Migration 0110's, which the downgrade puts back.
_ON_TASK_0110 = """
CREATE TRIGGER report_feed_task AFTER UPDATE OF state_id, deleted_at ON tasks
    FOR EACH ROW
    WHEN (OLD.state_id IS DISTINCT FROM NEW.state_id
          OR OLD.deleted_at IS DISTINCT FROM NEW.deleted_at)
    EXECUTE FUNCTION report_feed_on_task()
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "user_report_messages", sa.Column("idempotency_key", sa.String(200), nullable=True)
    )
    op.create_index(
        "uq_user_report_messages_idem",
        "user_report_messages",
        ["report_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.execute("DROP TRIGGER report_feed_task ON tasks")
    op.execute(_ON_TASK)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP TRIGGER report_feed_task ON tasks")
    op.execute(_ON_TASK_0110)
    op.drop_index("uq_user_report_messages_idem", table_name="user_report_messages")
    op.drop_column("user_report_messages", "idempotency_key")
