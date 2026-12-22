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

``report_feed.seq`` is given at the commit
    Each source's numbers must follow the order in which its changes commit,
    so a lock per source is taken before a number is. It was taken where the
    change was written and kept to the end of the transaction: one that moved
    two tasks held the first task, then the source's lock, then wanted the
    second task, and an operator answering on the second held that task and
    wanted the lock. The answer was the one undone. A change now only marks
    its row (``seq`` null), and a deferred trigger numbers every marked row of
    the transaction at its commit, source by source in one order: the lock is
    the last thing a transaction takes, and it is held for the commit alone.

Revision ID: 0113
Revises: 0112
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0113"
down_revision: str | None = "0112"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# A marked row is seen by its own transaction only: a committed one has a
# number. The first of the deferred triggers numbers them all, the rest find
# none left.
_NUMBERED_AT_COMMIT = """
CREATE OR REPLACE FUNCTION report_feed_touch(report uuid, source uuid) RETURNS void
    LANGUAGE sql
    SET search_path TO 'public', 'pg_temp'
    AS $$
      INSERT INTO report_feed (report_id, source_id, seq)
      VALUES (report, source, NULL)
      ON CONFLICT (report_id) DO UPDATE SET seq = NULL
    $$;

CREATE FUNCTION report_feed_number() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $$
    DECLARE
      src uuid;
    BEGIN
      FOR src IN SELECT DISTINCT source_id FROM report_feed WHERE seq IS NULL ORDER BY 1 LOOP
        PERFORM pg_advisory_xact_lock(hashtextextended('report_feed:' || src::text, 0));
        UPDATE report_feed SET seq = nextval('report_feed_seq')
         WHERE source_id = src AND seq IS NULL;
      END LOOP;
      RETURN NULL;
    END
    $$;

CREATE INDEX ix_report_feed_unnumbered ON report_feed (source_id) WHERE seq IS NULL;
CREATE CONSTRAINT TRIGGER report_feed_number AFTER INSERT OR UPDATE OF seq ON report_feed
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW WHEN (NEW.seq IS NULL)
    EXECUTE FUNCTION report_feed_number();
"""

# Migration 0110's, which the downgrade puts back.
_NUMBERED_WHEN_WRITTEN = """
DROP TRIGGER report_feed_number ON report_feed;
DROP FUNCTION report_feed_number();
DROP INDEX ix_report_feed_unnumbered;
CREATE OR REPLACE FUNCTION report_feed_touch(report uuid, source uuid) RETURNS void
    LANGUAGE sql
    SET search_path TO 'public', 'pg_temp'
    AS $$
      SELECT pg_advisory_xact_lock(hashtextextended('report_feed:' || source::text, 0));
      INSERT INTO report_feed (report_id, source_id, seq)
      VALUES (report, source, nextval('report_feed_seq'))
      ON CONFLICT (report_id) DO UPDATE SET seq = EXCLUDED.seq
    $$;
"""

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
    op.alter_column("report_feed", "seq", nullable=True)
    op.execute(_NUMBERED_AT_COMMIT)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP TRIGGER report_feed_task ON tasks")
    op.execute(_ON_TASK_0110)
    op.drop_index("uq_user_report_messages_idem", table_name="user_report_messages")
    op.drop_column("user_report_messages", "idempotency_key")
    op.execute(_NUMBERED_WHEN_WRITTEN)
    op.alter_column("report_feed", "seq", nullable=False)
