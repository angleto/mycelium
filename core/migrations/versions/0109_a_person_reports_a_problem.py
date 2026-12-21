"""A person reports a problem with Mycelium, and is answered where they filed
it (task 83019a33, docs/adr/0130).

``user_reports``
    One row per report. It lives in the workspace that handles it
    (``handler_org_id``), under the person the task was created for
    (``handler_user_id``, who later writes there on the report's behalf),
    and is read by that workspace and by the person who
    filed it (``reporter_user_id``), whatever workspace that person is in.
    The two clauses are the whole of who reads a report: the policy is
    split by command so that only the handling workspace inserts (the
    service enters it with ``as_tenant``), and both may update the columns
    the grant names. There is no DELETE grant: a report goes with its
    workspace or its reporter, by cascade.

``user_report_messages``
    The conversation. A message is read through its report: the policy asks
    ``user_reports`` itself, so it can never admit a message whose report
    the caller cannot read. Who may write which direction is the datastore's
    too: ``to_reporter`` only from the handling workspace, ``from_reporter``
    only by the reporter.

``system_settings.report_*``
    How this installation handles reports: ``off`` or ``here``, and for
    ``here`` the workspace, the project and the person a report's task is
    created under. A deleted workspace, project or person empties its
    column, and the service refuses to file until the platform
    administrator sets it again.

``user_report``, an actor kind
    What the activity log records for the task a report creates. It is the
    server acting on stored configuration, not the configured person, so
    ``caller_class()`` files it as the system.

``task_awaits_reporter(task)`` and ``tasks_start_guard()``
    A question to the reporter holds its task back as a dependency does: a
    model does not start a task while a question to its reporter is open.
    The guard of migration 0088 is replaced by the same body with that check
    added; ``readiness.held_back`` asks the same predicate.

Downgrade: narrowing the actor kinds fails on the CHECK once a report has
created a task, which is the honest outcome (as migration 0074).

Revision ID: 0109
Revises: 0108
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0109"
down_revision: str | None = "0108"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG = "(NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"
_USER = "(NULLIF(current_setting('app.current_user'::text, true), ''::text))::uuid"
_READS_REPORT = f"(handler_org_id = {_ORG} OR reporter_user_id = {_USER})"

_ACTOR_KINDS_BEFORE = (
    "human_direct",
    "human_api",
    "human_telegram",
    "agent_run",
    "mcp_token",
    "system",
    "issuer_api_key",
    "payment_connector",
    "ingest_connector",
    "human_stdio",
)
_ACTOR_KINDS_AFTER = (*_ACTOR_KINDS_BEFORE, "user_report")


def _kinds_sql(kinds: Sequence[str]) -> str:
    return ", ".join(f"'{k}'" for k in kinds)


def _set_actor_kinds(kinds: Sequence[str]) -> None:
    op.execute("ALTER TABLE activity_log DROP CONSTRAINT ck_activity_log_actor_kind")
    op.execute(
        "ALTER TABLE activity_log ADD CONSTRAINT ck_activity_log_actor_kind "
        f"CHECK (actor_kind IN ({_kinds_sql(kinds)}))"
    )
    op.execute(
        "ALTER TABLE entity_revision "
        "DROP CONSTRAINT ck_entity_revision_ck_entity_revision_actor_kind"
    )
    op.execute(
        "ALTER TABLE entity_revision ADD CONSTRAINT "
        "ck_entity_revision_ck_entity_revision_actor_kind "
        f"CHECK ((actor_kind)::text IN ({_kinds_sql(kinds)}))"
    )


_CALLER_CLASS = """
CREATE OR REPLACE FUNCTION caller_class() RETURNS text
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $fn$
    SELECT CASE
        WHEN k = '' THEN NULL
        WHEN k = 'human_api' AND s = '' THEN 'person'
        WHEN k IN ('human_telegram', 'human_stdio') THEN 'mediated'
        WHEN k IN ('system', 'human_direct'{extra}) AND s = '' THEN 'system'
        ELSE 'agent'
    END
      FROM (SELECT coalesce(current_setting('app.current_actor_kind', true), '') AS k,
                   coalesce(current_setting('app.current_actor_subject', true), '') AS s) AS c
$fn$
"""

_AWAITS_REPORTER = """
CREATE FUNCTION task_awaits_reporter(task uuid) RETURNS boolean
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $fn$
    SELECT EXISTS (
        SELECT 1
          FROM user_reports r
          JOIN user_report_messages m ON m.report_id = r.id
         WHERE r.task_id = task
           AND m.direction = 'to_reporter'
           AND m.asks_answer
           AND m.closed_at IS NULL
    )
$fn$
"""

_START_GUARD = """
CREATE OR REPLACE FUNCTION tasks_start_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    old_in_work boolean;
    new_in_work boolean;
    held text;
BEGIN
    IF NOT caller_is_model() THEN
        RETURN NEW;
    END IF;
    SELECT NOT (s.awaits_start OR s.is_terminal) INTO old_in_work
      FROM workflow_states s WHERE s.id = OLD.state_id;
    SELECT NOT (s.awaits_start OR s.is_terminal) INTO new_in_work
      FROM workflow_states s WHERE s.id = NEW.state_id;
    IF NOT (
        (NEW.state_id IS DISTINCT FROM OLD.state_id
         AND coalesce(new_in_work, false) AND NOT coalesce(old_in_work, false))
        OR (OLD.actual_start IS NULL AND NEW.actual_start IS NOT NULL
            AND NOT coalesce(new_in_work, false))
    ) THEN
        RETURN NEW;
    END IF;
    held := task_held_back_by(NEW.id);
    IF held IS NOT NULL THEN
        RAISE EXCEPTION 'task_held_back:%', held USING ERRCODE = 'MW004';
    END IF;{reporter}
    RETURN NEW;
END
$fn$
"""

_REPORTER_CHECK = """
    IF task_awaits_reporter(NEW.id) THEN
        RAISE EXCEPTION 'task_awaits_reporter:%', NEW.id USING ERRCODE = 'MW004';
    END IF;"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")

    op.add_column(
        "system_settings",
        sa.Column("report_mode", sa.String(16), nullable=False, server_default="off"),
    )
    op.create_check_constraint(
        "system_settings_report_mode", "system_settings", "report_mode IN ('off', 'here')"
    )
    op.add_column(
        "system_settings",
        sa.Column(
            "report_org_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "system_settings",
        sa.Column(
            "report_project_tag_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("tags.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "system_settings",
        sa.Column(
            "report_user_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )

    op.create_table(
        "user_reports",
        sa.Column("id", PG_UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "handler_org_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "handler_user_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "task_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("tasks.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "reporter_user_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "reporter_org_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("reporter_handle", sa.String(120), nullable=False),
        sa.Column("filed_by_agent", sa.String(200), nullable=True),
        sa.Column("interface", sa.String(16), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("context", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("stored_bytes", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(200), nullable=True),
        sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "interface IN ('web', 'mcp', 'cli', 'api')", name="ck_user_reports_interface"
        ),
        sa.CheckConstraint("btrim(body) <> ''", name="ck_user_reports_body"),
        sa.CheckConstraint("stored_bytes >= 0", name="ck_user_reports_stored_bytes"),
        sa.UniqueConstraint("reporter_user_id", "idempotency_key", name="uq_user_reports_idem"),
    )
    op.create_index("ix_user_reports_handler_org_id", "user_reports", ["handler_org_id"])
    op.create_index("ix_user_reports_task_id", "user_reports", ["task_id"], unique=True)
    op.create_index("ix_user_reports_reporter", "user_reports", ["reporter_user_id", "created_at"])

    op.create_table(
        "user_report_messages",
        sa.Column("id", PG_UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "report_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("user_reports.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("direction", sa.String(16), nullable=False),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("asks_answer", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("action", sa.String(16), nullable=True),
        sa.Column(
            "author_user_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("author_handle", sa.String(120), nullable=False),
        sa.Column("by_agent", sa.String(200), nullable=True),
        sa.Column("stored_bytes", sa.Integer(), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "direction IN ('to_reporter', 'from_reporter')",
            name="ck_user_report_messages_direction",
        ),
        sa.CheckConstraint(
            "action IS NULL OR action IN ('confirm', 'still_broken', 'withdraw')",
            name="ck_user_report_messages_action",
        ),
        # A question is asked of the reporter; the reporter's actions are the
        # reporter's. Neither crosses to the other direction.
        sa.CheckConstraint(
            "(direction = 'to_reporter' AND action IS NULL)"
            " OR (direction = 'from_reporter' AND NOT asks_answer)",
            name="ck_user_report_messages_shape",
        ),
        sa.CheckConstraint(
            "btrim(body) <> '' OR action IS NOT NULL", name="ck_user_report_messages_body"
        ),
        sa.CheckConstraint("stored_bytes >= 0", name="ck_user_report_messages_stored_bytes"),
    )
    op.create_index(
        "ix_user_report_messages_report", "user_report_messages", ["report_id", "created_at"]
    )

    for table in ("user_reports", "user_report_messages"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")

    op.execute(
        f"CREATE POLICY p_user_reports_read ON user_reports FOR SELECT USING {_READS_REPORT}"
    )
    op.execute(
        "CREATE POLICY p_user_reports_insert ON user_reports FOR INSERT "
        f"WITH CHECK (handler_org_id = {_ORG})"
    )
    op.execute(
        f"CREATE POLICY p_user_reports_update ON user_reports FOR UPDATE "
        f"USING {_READS_REPORT} WITH CHECK {_READS_REPORT}"
    )
    create_owner_session_policy(op.get_bind(), "user_reports")
    op.execute("GRANT SELECT, INSERT ON TABLE user_reports TO mycelium_app")
    op.execute(
        "GRANT UPDATE (task_id, withdrawn_at, confirmed_at, updated_at) "
        "ON TABLE user_reports TO mycelium_app"
    )

    # The subquery reads user_reports under its own policy, so a message is
    # visible exactly when its report is.
    op.execute(
        "CREATE POLICY p_user_report_messages_read ON user_report_messages FOR SELECT "
        "USING (EXISTS (SELECT 1 FROM user_reports r WHERE r.id = report_id))"
    )
    _speaks = (
        "EXISTS (SELECT 1 FROM user_reports r WHERE r.id = report_id AND ("
        f"(direction = 'to_reporter' AND r.handler_org_id = {_ORG})"
        f" OR (direction = 'from_reporter' AND r.reporter_user_id = {_USER})))"
    )
    op.execute(
        f"CREATE POLICY p_user_report_messages_insert ON user_report_messages FOR INSERT "
        f"WITH CHECK ({_speaks})"
    )
    op.execute(
        "CREATE POLICY p_user_report_messages_update ON user_report_messages FOR UPDATE "
        "USING (EXISTS (SELECT 1 FROM user_reports r WHERE r.id = report_id)) "
        "WITH CHECK (EXISTS (SELECT 1 FROM user_reports r WHERE r.id = report_id))"
    )
    create_owner_session_policy(op.get_bind(), "user_report_messages")
    op.execute("GRANT SELECT, INSERT ON TABLE user_report_messages TO mycelium_app")
    op.execute("GRANT UPDATE (closed_at, seen_at) ON TABLE user_report_messages TO mycelium_app")

    _set_actor_kinds(_ACTOR_KINDS_AFTER)
    op.execute(_CALLER_CLASS.format(extra=", 'user_report'"))

    op.execute(_AWAITS_REPORTER)
    op.execute("GRANT EXECUTE ON FUNCTION task_awaits_reporter(uuid) TO mycelium_app")
    op.execute(_START_GUARD.format(reporter=_REPORTER_CHECK))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(_START_GUARD.format(reporter=""))
    op.execute("DROP FUNCTION task_awaits_reporter(uuid)")
    op.execute(_CALLER_CLASS.format(extra=""))
    _set_actor_kinds(_ACTOR_KINDS_BEFORE)
    op.drop_table("user_report_messages")
    op.drop_table("user_reports")
    op.drop_constraint("system_settings_report_mode", "system_settings", type_="check")
    for column in ("report_user_id", "report_project_tag_id", "report_org_id", "report_mode"):
        op.drop_column("system_settings", column)
