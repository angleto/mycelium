"""Another installation reports here over a signed channel (task 856a8766,
docs/adr/0130 decisions 14-17).

``report_sources``
    An installation paired by the platform administrator: the public half of
    the Ed25519 key it generated (the private half never leaves it), its
    fingerprint, the keyed digest of an outstanding one-time pairing code,
    and its state. Platform-wide, no tenant: like ``system_settings`` it has
    no row-level policy, and only the platform administrator's routes and the
    intake surface reach it.

``report_source_tokens``
    The ``jti`` of every token accepted, kept as long as the signature check
    could still accept it, so a token is accepted once.

``report_feed``
    One row per report filed by a source, whose ``seq`` moves forward each
    time something the source can read about it changes: the report itself,
    a message, the state of its task. The source reads the rows after its
    cursor and, for each, the report as it is now. The row says only that a
    report changed; what the source then reads goes through the policies of
    ``user_reports``, so the feed carries no tenant data and has no policy.
    Kept by triggers, the one place that sees every change whatever service
    makes it.

``user_reports``
    A report has a reporter user or a source, exactly one. A source's report
    carries the reporter as the source declared them (``reporter_name``,
    ``reporter_handle``), shown as declared. The read, update and message
    insert policies gain one clause: ``source_id`` equals
    ``app.current_report_source``, which the intake service sets only after
    a request's signature verified against that source's key. A source reads
    the reports it filed and nothing else, enforced here as a workspace is.

What this does not protect against: application code that sets
``app.current_report_source`` without a verified signature, as code that
sets ``app.current_org`` without a session would; one module sets it
(``db.as_report_source``) and only the intake service calls it.

Revision ID: 0110
Revises: 0109
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision: str = "0110"
down_revision: str | None = "0109"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG = "(NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"
_USER = "(NULLIF(current_setting('app.current_user'::text, true), ''::text))::uuid"
_SOURCE = "(NULLIF(current_setting('app.current_report_source'::text, true), ''::text))::uuid"

_READS_BEFORE = f"(handler_org_id = {_ORG} OR reporter_user_id = {_USER})"
_READS_AFTER = f"(handler_org_id = {_ORG} OR reporter_user_id = {_USER} OR source_id = {_SOURCE})"


def _speaks(source_clause: bool) -> str:
    from_reporter = f"r.reporter_user_id = {_USER}"
    if source_clause:
        from_reporter = f"({from_reporter} OR r.source_id = {_SOURCE})"
    return (
        "EXISTS (SELECT 1 FROM user_reports r WHERE r.id = report_id AND ("
        f"(direction = 'to_reporter' AND r.handler_org_id = {_ORG})"
        f" OR (direction = 'from_reporter' AND {from_reporter})))"
    )


def _policies(reads: str, speaks: str) -> None:
    for name, table in (
        ("p_user_reports_read", "user_reports"),
        ("p_user_reports_update", "user_reports"),
        ("p_user_report_messages_insert", "user_report_messages"),
    ):
        op.execute(f"DROP POLICY {name} ON {table}")
    op.execute(f"CREATE POLICY p_user_reports_read ON user_reports FOR SELECT USING {reads}")
    op.execute(
        f"CREATE POLICY p_user_reports_update ON user_reports FOR UPDATE "
        f"USING {reads} WITH CHECK {reads}"
    )
    op.execute(
        f"CREATE POLICY p_user_report_messages_insert ON user_report_messages FOR INSERT "
        f"WITH CHECK ({speaks})"
    )


_FEED_FUNCTIONS = """
-- One source's numbers are given in the order its changes commit: the lock is
-- held to the end of the transaction. A sequence alone numbers them in the
-- order they are written, and a change numbered first but committed last would
-- fall behind a cursor already read past it, and never reach the source.
-- Writers on different sources do not wait for each other.
CREATE FUNCTION report_feed_touch(report uuid, source uuid) RETURNS void
    LANGUAGE sql
    SET search_path TO 'public', 'pg_temp'
    AS $$
      SELECT pg_advisory_xact_lock(hashtextextended('report_feed:' || source::text, 0));
      INSERT INTO report_feed (report_id, source_id, seq)
      VALUES (report, source, nextval('report_feed_seq'))
      ON CONFLICT (report_id) DO UPDATE SET seq = EXCLUDED.seq
    $$;

CREATE FUNCTION report_feed_on_report() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $$
    BEGIN
      IF NEW.source_id IS NOT NULL THEN
        PERFORM report_feed_touch(NEW.id, NEW.source_id);
      END IF;
      RETURN NULL;
    END
    $$;

CREATE FUNCTION report_feed_on_message() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $$
    DECLARE
      src uuid;
    BEGIN
      SELECT source_id INTO src FROM user_reports WHERE id = NEW.report_id;
      IF src IS NOT NULL THEN
        PERFORM report_feed_touch(NEW.report_id, src);
      END IF;
      RETURN NULL;
    END
    $$;

-- Runs as whoever moves the task, who is in the task's workspace, which is
-- the workspace handling the report: the report is visible to them.
CREATE FUNCTION report_feed_on_task() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $$
    DECLARE
      r record;
    BEGIN
      FOR r IN SELECT id, source_id FROM user_reports
               WHERE task_id = NEW.id AND source_id IS NOT NULL LOOP
        PERFORM report_feed_touch(r.id, r.source_id);
      END LOOP;
      RETURN NULL;
    END
    $$;

CREATE TRIGGER report_feed_report AFTER INSERT OR UPDATE ON user_reports
    FOR EACH ROW EXECUTE FUNCTION report_feed_on_report();

-- A message written, or a question closed. The instant the source says it
-- read a message is not news to the source.
CREATE TRIGGER report_feed_message_insert AFTER INSERT ON user_report_messages
    FOR EACH ROW EXECUTE FUNCTION report_feed_on_message();
CREATE TRIGGER report_feed_message_closed AFTER UPDATE OF closed_at ON user_report_messages
    FOR EACH ROW WHEN (OLD.closed_at IS DISTINCT FROM NEW.closed_at)
    EXECUTE FUNCTION report_feed_on_message();

CREATE TRIGGER report_feed_task AFTER UPDATE OF state_id, deleted_at ON tasks
    FOR EACH ROW
    WHEN (OLD.state_id IS DISTINCT FROM NEW.state_id
          OR OLD.deleted_at IS DISTINCT FROM NEW.deleted_at)
    EXECUTE FUNCTION report_feed_on_task();
"""

_FEED_DROP = """
DROP TRIGGER IF EXISTS report_feed_task ON tasks;
DROP TRIGGER IF EXISTS report_feed_message_closed ON user_report_messages;
DROP TRIGGER IF EXISTS report_feed_message_insert ON user_report_messages;
DROP TRIGGER IF EXISTS report_feed_report ON user_reports;
DROP FUNCTION IF EXISTS report_feed_on_task();
DROP FUNCTION IF EXISTS report_feed_on_message();
DROP FUNCTION IF EXISTS report_feed_on_report();
DROP FUNCTION IF EXISTS report_feed_touch(uuid, uuid);
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "report_sources",
        sa.Column("id", PG_UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("public_key", sa.LargeBinary(), nullable=True),
        sa.Column("key_fingerprint", sa.String(32), nullable=True),
        sa.Column("pairing_code_digest", sa.LargeBinary(), nullable=True),
        sa.Column("pairing_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("client_info", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("paired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("suspended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_by_user_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'active', 'revoked')", name="ck_report_sources_status"
        ),
        sa.CheckConstraint(
            "public_key IS NULL OR octet_length(public_key) = 32",
            name="ck_report_sources_public_key",
        ),
        sa.CheckConstraint(
            "status <> 'active' OR public_key IS NOT NULL", name="ck_report_sources_active_key"
        ),
        sa.CheckConstraint("btrim(name) <> ''", name="ck_report_sources_name"),
    )
    op.create_index(
        "ix_report_sources_pairing_code_digest",
        "report_sources",
        ["pairing_code_digest"],
        unique=True,
        postgresql_where=sa.text("pairing_code_digest IS NOT NULL"),
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON TABLE report_sources TO mycelium_app")

    op.create_table(
        "report_source_tokens",
        sa.Column(
            "source_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("report_sources.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("jti", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("source_id", "jti", name="pk_report_source_tokens"),
    )
    op.create_index("ix_report_source_tokens_expires_at", "report_source_tokens", ["expires_at"])
    op.execute("GRANT SELECT, INSERT, DELETE ON TABLE report_source_tokens TO mycelium_app")

    op.add_column(
        "user_reports",
        sa.Column(
            "source_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("report_sources.id", ondelete="RESTRICT"),
            nullable=True,
        ),
    )
    op.add_column("user_reports", sa.Column("reporter_name", sa.String(200), nullable=True))
    op.alter_column("user_reports", "reporter_user_id", nullable=True)
    op.create_check_constraint(
        "ck_user_reports_reporter",
        "user_reports",
        "(reporter_user_id IS NULL) <> (source_id IS NULL)",
    )
    op.create_index(
        "uq_user_reports_source_idem",
        "user_reports",
        ["source_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("source_id IS NOT NULL"),
    )
    op.create_index("ix_user_reports_source", "user_reports", ["source_id", "created_at"])
    _policies(_READS_AFTER, _speaks(source_clause=True))

    op.execute("CREATE SEQUENCE report_feed_seq")
    op.create_table(
        "report_feed",
        sa.Column(
            "report_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("user_reports.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "source_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("report_sources.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("seq", sa.BigInteger(), nullable=False),
    )
    op.create_index("ix_report_feed_source_seq", "report_feed", ["source_id", "seq"])
    op.execute("GRANT SELECT, INSERT, UPDATE ON TABLE report_feed TO mycelium_app")
    op.execute("GRANT USAGE ON SEQUENCE report_feed_seq TO mycelium_app")
    op.execute(_FEED_FUNCTIONS)
    # The triggers run as whoever writes the report, a message or the task,
    # and call this as that role.
    op.execute("GRANT EXECUTE ON FUNCTION report_feed_touch(uuid, uuid) TO mycelium_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(_FEED_DROP)
    op.drop_table("report_feed")
    op.execute("DROP SEQUENCE report_feed_seq")
    _policies(_READS_BEFORE, _speaks(source_clause=False))
    op.drop_index("ix_user_reports_source", table_name="user_reports")
    op.drop_index("uq_user_reports_source_idem", table_name="user_reports")
    op.drop_constraint("ck_user_reports_reporter", "user_reports", type_="check")
    op.execute("DELETE FROM user_reports WHERE reporter_user_id IS NULL")
    op.alter_column("user_reports", "reporter_user_id", nullable=False)
    op.drop_column("user_reports", "reporter_name")
    op.drop_column("user_reports", "source_id")
    op.drop_table("report_source_tokens")
    op.drop_table("report_sources")
