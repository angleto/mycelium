"""Every write by a model names the worker that made it (task 06283377,
docs/adr/0115).

``entity_revision.worker_id`` and ``activity_log.worker_id``
    The working session (``agent_workers``) the write was made under, or
    NULL when the caller named none: a person, the server, a model with no
    credential of its own. Several sessions share one credential, so before
    this column a revision or a log entry named the credential and nothing
    told the sessions apart.

    Written by the database and by nobody else: a ``BEFORE INSERT`` trigger
    sets it from ``app.current_worker``, the transaction setting
    ``db.tenant_session`` arms next to ``app.current_actor_kind`` and
    ``app.current_actor_subject`` once the worker is validated as open and
    the caller's own. A value an insert carries is overwritten, so no service
    passes the worker by hand and none can pass a wrong one. No foreign key,
    as ``actor_subject_id`` beside it: ``activity_log`` is append-only, and a
    ``SET NULL`` on a deleted worker would be an update the append-only
    trigger refuses.

``capability_tokens.worker_id``
    The worker of the call that minted the capability, stamped by the same
    trigger. Its redemption is that session's act carried out by whoever
    holds the URL, and writes as that worker (``capability_tokens.arm_worker``).

``agent_workers.hosted_kind`` and ``agent_workers.hosted_key``
    The execution the server minted the worker for when the server is the
    host: a dispatched run (``agent_run``, its id) or a Telegram turn
    (``telegram_turn``, the update it answers). Such a worker is bound to
    that execution and to no credential: no caller can name it
    (``agent_workers.belongs_to``), so it is never one of the person's
    workers, though it carries no token. Both or neither, by CHECK.

``tasks`` and ``comments``: ``trg_*_task_write_needs_worker``
    A model that writes on a task without a worker is refused with SQLSTATE
    MW005, which ``db._refusal_from_trigger`` turns into
    ``task.write.needs_worker``: a model with a credential of its own, a
    dispatched run, a Telegram turn (``db._needs_worker`` says which).
    ``tenant_session`` and ``with_actor`` arm ``app.task_write_needs_worker``
    for such a caller when ``task_lease_required_for_agents`` is on; the
    classification stays in ``services.caller`` and the setting in
    ``config``, and this only refuses. A comment is a write on a task when it
    is anchored to one.

``ix_activity_log_worker_ts`` and ``ix_entity_revision_worker_edit``
    What ``services.attribution.writes_by_workers`` reads: the writes of a
    few workers since an instant. Partial on ``worker_id IS NOT NULL``, so
    the history written before this revision (all NULL) and every person's
    write cost them nothing. Built CONCURRENTLY, for the reason migration
    0034 gives: ``activity_log`` is written by almost every request and a
    plain build blocks every insert into it. The build runs outside the
    migration's transaction, so everything before it is written to be run
    again: if a build fails, a rerun repeats the whole upgrade without
    tripping on what the first attempt committed, and drops an INVALID
    leftover first.

Downgrade drops the triggers, the functions, the indexes and the columns:
the attribution of the writes made since is lost, which is what a downgrade
of the feature means.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0079"
down_revision: str | None = "0077"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("activity_log", "entity_revision", "capability_tokens")

# A setting that is not a uuid is not a worker: the application sets it only
# from a validated id, and anything else is a session that armed none.
_STAMP = """
CREATE OR REPLACE FUNCTION stamp_current_worker() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    w text := coalesce(current_setting('app.current_worker', true), '');
BEGIN
    NEW.worker_id := CASE WHEN w ~ '^[0-9a-fA-F-]{36}$' THEN w::uuid END;
    RETURN NEW;
END
$fn$
"""

# An update that changes nothing but ``actual_start`` is not a write on the
# task: it is the derived marker another act sets (a time entry logged on
# the task, ``time_tracking._touch_actual_start``), and that act is allowed
# with a grant that cannot open a worker (``time:log``, docs/adr/0089).
_DERIVED_ONLY = "'{actual_start,updated_at}'::text[]"

_GUARD_TASKS = f"""
CREATE OR REPLACE FUNCTION tasks_write_needs_worker() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF coalesce(current_setting('app.task_write_needs_worker', true), '') <> 'on' THEN
        RETURN coalesce(NEW, OLD);
    END IF;
    IF TG_OP = 'UPDATE'
       AND to_jsonb(NEW) - {_DERIVED_ONLY} = to_jsonb(OLD) - {_DERIVED_ONLY} THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'task_write_needs_worker' USING ERRCODE = 'MW005';
END
$fn$
"""

# Branching on TG_OP rather than reading ``coalesce(NEW.task_id,
# OLD.task_id)``: the record that does not exist in an operation is not
# read at all.
_GUARD_COMMENTS = """
CREATE OR REPLACE FUNCTION comments_write_needs_worker() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    on_task boolean;
BEGIN
    IF coalesce(current_setting('app.task_write_needs_worker', true), '') <> 'on' THEN
        RETURN coalesce(NEW, OLD);
    END IF;
    IF TG_OP = 'INSERT' THEN
        on_task := NEW.task_id IS NOT NULL;
    ELSIF TG_OP = 'UPDATE' THEN
        on_task := NEW.task_id IS NOT NULL OR OLD.task_id IS NOT NULL;
    ELSE
        on_task := OLD.task_id IS NOT NULL;
    END IF;
    IF on_task THEN
        RAISE EXCEPTION 'task_write_needs_worker' USING ERRCODE = 'MW005';
    END IF;
    RETURN coalesce(NEW, OLD);
END
$fn$
"""

_INDEXES = (
    (
        "ix_activity_log_worker_ts",
        "activity_log (worker_id, ts) WHERE worker_id IS NOT NULL",
    ),
    (
        "ix_entity_revision_worker_edit",
        "entity_revision (worker_id, last_edit_at) WHERE worker_id IS NOT NULL",
    ),
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS worker_id uuid")
    op.execute("ALTER TABLE agent_workers ADD COLUMN IF NOT EXISTS hosted_kind varchar(32)")
    op.execute("ALTER TABLE agent_workers ADD COLUMN IF NOT EXISTS hosted_key varchar(128)")
    op.execute("ALTER TABLE agent_workers DROP CONSTRAINT IF EXISTS ck_agent_workers_hosted")
    op.execute(
        "ALTER TABLE agent_workers ADD CONSTRAINT ck_agent_workers_hosted CHECK ("
        "(hosted_kind IS NULL AND hosted_key IS NULL) OR "
        "(hosted_kind IN ('agent_run', 'telegram_turn') AND hosted_key IS NOT NULL "
        "AND opened_by_token_id IS NULL))"
    )
    op.execute(_STAMP)
    for table in _TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_stamp_worker ON {table}")
        op.execute(
            f"CREATE TRIGGER trg_{table}_stamp_worker BEFORE INSERT ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION stamp_current_worker()"
        )
    op.execute(_GUARD_TASKS)
    op.execute(_GUARD_COMMENTS)
    for table, fn in (
        ("tasks", "tasks_write_needs_worker"),
        ("comments", "comments_write_needs_worker"),
    ):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_task_write_needs_worker ON {table}")
        op.execute(
            f"CREATE TRIGGER trg_{table}_task_write_needs_worker "
            f"BEFORE INSERT OR UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {fn}()"
        )
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '10s'")
        try:
            for name, definition in _INDEXES:
                invalid = (
                    op.get_bind()
                    .execute(
                        sa.text(
                            "SELECT NOT i.indisvalid FROM pg_index i "
                            "JOIN pg_class c ON c.oid = i.indexrelid "
                            "JOIN pg_namespace n ON n.oid = c.relnamespace "
                            "WHERE c.relname = :name AND n.nspname = current_schema()"
                        ),
                        {"name": name},
                    )
                    .scalar()
                )
                if invalid:
                    op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
                op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {definition}")
        finally:
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    # The indexes are dropped inside the migration's transaction, not
    # CONCURRENTLY. A build is built concurrently because it reads the whole
    # table while holding its lock; a drop holds the lock only for the
    # catalog change, bounded here by lock_timeout. An autocommit block
    # would instead commit every revision downgraded before this one, so a
    # downgrade refused further down (0045's, docs/adr/0086) would leave
    # the schema half-way rather than where it was.
    op.execute("SET LOCAL lock_timeout = '10s'")
    for name, _definition in _INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")
    for table in ("tasks", "comments"):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_task_write_needs_worker ON {table}")
    op.execute("DROP FUNCTION IF EXISTS tasks_write_needs_worker()")
    op.execute("DROP FUNCTION IF EXISTS comments_write_needs_worker()")
    for table in _TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_stamp_worker ON {table}")
    op.execute("DROP FUNCTION IF EXISTS stamp_current_worker()")
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS worker_id")
    op.execute("ALTER TABLE agent_workers DROP CONSTRAINT IF EXISTS ck_agent_workers_hosted")
    op.execute("ALTER TABLE agent_workers DROP COLUMN IF EXISTS hosted_key")
    op.execute("ALTER TABLE agent_workers DROP COLUMN IF EXISTS hosted_kind")
