"""A lease lives as long as its worker, and a worker that lost one writes
nothing more on the task until it takes it again (task 648296e7, revision 3;
theory/Lease.sym, claim 2b).

Measured on 2026-12-15 over 200 leases taken since 2026-12-12: 25 ended
because their deadline passed, and the worker of 21 of them was still alive
(it took other leases afterwards, 16 of them the same task again). A lease
lasted the hour it was granted whatever its worker did, since a call to the
hub stamped the worker as seen and nothing else. And the worker that lost a
task went on writing on it: only a move checks possession, and nothing in
the database read ``task_leases`` on a write of content.

``task_leases.ttl_seconds``, ``task_leases.budget_spent_before``
    What a take or a renewal granted, kept on the row so the deadline can be
    pushed again without the caller: the seconds asked for, once clamped to
    the TTL bounds; and, for a model on a task with a budget in seconds, the
    whole seconds the task's other possessions had spent when the row was
    admitted (``escalations.spent_by_others``). The other possessions are
    all released while this one is live (one unreleased row per task), so
    the number does not move under it. NULL ttl is a row taken before this
    revision, which is pushed by the configured default; NULL spend is a
    grant no budget bounded.

``task_leases.touched_at``
    When the holder last wrote on the task, stamped by
    ``task_write_lease_lost`` on each write it lets through for the live
    holder. A lease no longer lapses while its worker lives, so a worker that
    is alive and has stopped working on the task keeps it: this is what lets
    the person see that (``TaskLease.idle_since``), and take it back if they
    want, rather than a deadline taking it for them. NULL is a holder that
    has not written since the take.

``task_leases_keep_alive(workers, default_ttl)``
    Pushes the deadline of every live lease the open ``workers`` hold (not
    released, deadline not yet passed: one past it is dead, reclaimable by
    anybody, and is not brought back) to ``now() + ttl``, once that gains at
    least a minute (half the TTL under two minutes) or reaches the budget's
    bound: a worker calls many times a minute, and a write of the lease per
    call would buy seconds nobody needs, so after a call the deadline is at
    most a minute short of the TTL. Never past what the task's budget in
    seconds leaves (``acquired_at + budget_seconds - budget_spent_before``,
    the bound ``_admit`` grants a take), never earlier than it already was, and not on
    a task waiting for a person (a model neither takes nor extends one,
    theory/Escalate.sym, MRENEW). It is the step ``LEXTEND`` of
    theory/Lease.sym with the grant capped inside the budget, so the
    renewal's theorems hold of it. Rows another transaction holds are
    skipped, never waited on: the caller is the stamp of a worker's last
    sign of life, which runs after the call has committed and must not hold
    the next call (``db._stamp_seen``), and a session's hook
    (``agent_sessions.report``). The deadline stays, as the detection of a
    worker that died: a worker whose calls and whose session both fall
    silent for its TTL loses the lease to the sweep, as before.

``task_lease_holder_name(lease)``
    The name the refusals give for whoever holds a task: the worker's label,
    or its id when it gave none, or the user's handle for a lease taken with
    no worker. The one implementation: ``task_leases.held_by`` reads it too.

``task_write_lease_lost(task)``
    NULL when the caller may write on the task, otherwise the name of whoever
    holds it now (``nobody`` when nobody does). A model whose worker
    (``app.current_worker``) holds the task's unreleased lease writes; with a
    fence presented (``app.lease_fence``) only if the lease carries it. A
    worker that does not hold it writes unless its last lease on the task
    ended ``expired`` or ``preempted``, and never when it presents a fence.
    A person, a model with no worker, and a worker that never held the task
    or gave it back are not judged. That is ``WRITES`` of theory/Lease.sym.

    The task's row is locked ``FOR KEY SHARE`` before the lease is read.
    A take holds the row ``FOR UPDATE`` until it commits, so the read waits
    for a take in flight and sees its lease. Without the lock, measured on
    Postgres 16 (note 07f55b3e): a comment inserted by the worker that lost
    the task while another took it committed after the take, because a child
    insert takes the task's lock only in its foreign-key check, which runs
    after the BEFORE trigger.

``trg_<table>_lease_lost`` on ``tasks``, ``task_tags``,
``task_checklist_items``, ``task_collaborators``, ``task_dependencies``,
``comments`` and ``note_task_link``
    Every write that names a task as its context: the set migration 0093
    holds while a task waits for a person, the comments on the task, and the
    links from notes to it. A refused write raises SQLSTATE MW007, which
    ``db._refusal_from_trigger`` turns into ``task.lease.fence_stale`` with
    the name of the holder. On ``tasks`` an UPDATE that moves only
    ``version``, ``updated_at`` and ``actual_start`` is not a write of the
    task (0093's columns). A memory written with the task as its source is
    judged by the same function, called by ``memory.memory_write``: a
    trigger on ``blob_sources`` would also judge the search index, which a
    write on one task rewrites for others.

What this does not cover: the rule reads who is calling from the session's
settings, as every rule of 0062 does (``caller_is_model``); and a write of
a note that names no task (``create_note``, ``update_note_part``) is not a
write on any task, so it is not judged, by decision of the task.

Revision ID: 0098
Revises: 0097
Create Date: 2026-12-15
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0098"
down_revision: str | None = "0097"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Columns of ``task_leases`` the application now inserts and updates.
LEASE_COLUMNS_ADDED = ("ttl_seconds", "budget_spent_before")
#: Written only by ``task_write_lease_lost``, as the caller: an update, never
#: part of the insert of a take.
LEASE_COLUMNS_UPDATED = ("touched_at",)

_KEEP_ALIVE = """
CREATE FUNCTION task_leases_keep_alive(workers uuid[], default_ttl integer) RETURNS integer
LANGUAGE sql VOLATILE SET search_path = public, pg_temp AS $fn$
    WITH mine AS (
        SELECT l.id,
               coalesce(l.ttl_seconds, default_ttl) AS ttl,
               now() + make_interval(secs => coalesce(l.ttl_seconds, default_ttl)) AS want,
               CASE WHEN l.budget_spent_before IS NULL OR t.budget_seconds IS NULL
                    THEN 'infinity'::timestamptz
                    ELSE l.acquired_at
                         + make_interval(secs => t.budget_seconds - l.budget_spent_before)
               END AS cap
          FROM task_leases l
          JOIN agent_workers w ON w.id = l.holder_worker_id AND w.closed_at IS NULL
          JOIN tasks t ON t.id = l.task_id
         WHERE l.holder_worker_id = ANY (workers)
           AND l.released_at IS NULL
           AND l.expires_at > now()
           AND task_waiting_reason(l.task_id) IS NULL
           FOR NO KEY UPDATE OF l SKIP LOCKED
    ), pushed AS (
        UPDATE task_leases l
           SET expires_at = least(m.want, m.cap), version = l.version + 1
          FROM mine m
         WHERE l.id = m.id AND l.released_at IS NULL
           AND least(m.want, m.cap) > l.expires_at
           AND (least(m.want, m.cap) = m.cap
                OR m.want >= l.expires_at + make_interval(secs => least(60, m.ttl / 2)))
        RETURNING l.id
    )
    SELECT count(*)::integer FROM pushed
$fn$
"""

_HOLDER_NAME = """
CREATE FUNCTION task_lease_holder_name(lease uuid) RETURNS text
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $fn$
    SELECT CASE
             WHEN l.holder_worker_id IS NOT NULL
               THEN coalesce(nullif(w.label, ''), l.holder_worker_id::text)
             WHEN l.holder_user_id IS NULL THEN '(deleted)'
             ELSE coalesce(u.handle, l.holder_user_id::text)
           END
      FROM task_leases l
      LEFT JOIN agent_workers w ON w.id = l.holder_worker_id
      LEFT JOIN users u ON u.id = l.holder_user_id
     WHERE l.id = lease
$fn$
"""

_LEASE_LOST = """
CREATE FUNCTION task_write_lease_lost(task uuid) RETURNS text
LANGUAGE plpgsql VOLATILE SET search_path = public, pg_temp AS $fn$
DECLARE
    me uuid;
    fence text;
    live_id uuid;
    live_worker uuid;
    live_fence bigint;
    last_reason text;
BEGIN
    IF task IS NULL OR NOT caller_is_model() THEN
        RETURN NULL;
    END IF;
    me := CASE WHEN current_setting('app.current_worker', true)
                    ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
               THEN current_setting('app.current_worker', true)::uuid END;
    IF me IS NULL THEN
        RETURN NULL;
    END IF;
    fence := nullif(current_setting('app.lease_fence', true), '');
    -- Before the lease is read: a take in flight holds this row FOR UPDATE.
    PERFORM 1 FROM tasks WHERE id = task FOR KEY SHARE;
    SELECT l.id, l.holder_worker_id, l.fence INTO live_id, live_worker, live_fence
      FROM task_leases l
     WHERE l.task_id = task AND l.released_at IS NULL;
    IF live_worker = me AND (fence IS NULL OR fence = live_fence::text) THEN
        UPDATE task_leases SET touched_at = now()
         WHERE id = live_id AND touched_at IS DISTINCT FROM now();
        RETURN NULL;
    END IF;
    IF fence IS NULL AND live_worker IS DISTINCT FROM me THEN
        SELECT l.release_reason INTO last_reason
          FROM task_leases l
         WHERE l.task_id = task AND l.holder_worker_id = me
         ORDER BY l.fence DESC
         LIMIT 1;
        IF last_reason IS NULL OR last_reason NOT IN ('expired', 'preempted') THEN
            RETURN NULL;
        END IF;
    END IF;
    RETURN coalesce(task_lease_holder_name(live_id), 'nobody');
END
$fn$
"""

# One task id per argument, NULLs skipped: the first that refuses raises.
_REFUSE = """
CREATE FUNCTION task_write_refuse_lost(VARIADIC tasks uuid[]) RETURNS void
LANGUAGE plpgsql VOLATILE SET search_path = public, pg_temp AS $fn$
DECLARE
    t uuid;
    holder text;
BEGIN
    FOREACH t IN ARRAY tasks LOOP
        holder := task_write_lease_lost(t);
        IF holder IS NOT NULL THEN
            RAISE EXCEPTION 'task_lease_lost:%', holder USING ERRCODE = 'MW007';
        END IF;
    END LOOP;
END
$fn$
"""

_GUARD_TASKS = """
CREATE FUNCTION tasks_lease_lost() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF TG_OP = 'UPDATE'
       AND (to_jsonb(NEW) - 'version' - 'updated_at' - 'actual_start')
           IS NOT DISTINCT FROM (to_jsonb(OLD) - 'version' - 'updated_at' - 'actual_start') THEN
        RETURN NEW;
    END IF;
    PERFORM task_write_refuse_lost(OLD.id);
    RETURN coalesce(NEW, OLD);
END
$fn$
"""

_GUARD_ONE_TASK = """
CREATE FUNCTION {table}_lease_lost() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF TG_OP = 'INSERT' THEN
        PERFORM task_write_refuse_lost(NEW.task_id);
    ELSIF TG_OP = 'UPDATE' THEN
        PERFORM task_write_refuse_lost(OLD.task_id, NEW.task_id);
    ELSE
        PERFORM task_write_refuse_lost(OLD.task_id);
    END IF;
    RETURN coalesce(NEW, OLD);
END
$fn$
"""

_GUARD_DEPENDENCIES = """
CREATE FUNCTION task_dependencies_lease_lost() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF TG_OP = 'INSERT' THEN
        PERFORM task_write_refuse_lost(NEW.successor_id, NEW.predecessor_id);
    ELSIF TG_OP = 'UPDATE' THEN
        PERFORM task_write_refuse_lost(OLD.successor_id, OLD.predecessor_id,
                                       NEW.successor_id, NEW.predecessor_id);
    ELSE
        PERFORM task_write_refuse_lost(OLD.successor_id, OLD.predecessor_id);
    END IF;
    RETURN coalesce(NEW, OLD);
END
$fn$
"""

# Tables of one task, with a ``task_id`` column. ``comments.task_id`` is NULL
# for a comment on a note, which the function skips.
_ONE_TASK_TABLES = (
    "task_tags",
    "task_checklist_items",
    "task_collaborators",
    "comments",
    "note_task_link",
)

_FUNCTIONS = (
    ("task_leases_keep_alive", "uuid[], integer"),
    ("task_lease_holder_name", "uuid"),
    ("task_write_lease_lost", "uuid"),
    ("task_write_refuse_lost", "VARIADIC uuid[]"),
)


def upgrade() -> None:
    # Adding columns and row triggers takes a lock on each table that queues
    # behind its open readers: the budget of 0062 and 0093.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        "ALTER TABLE task_leases ADD COLUMN ttl_seconds integer"
        " CONSTRAINT ck_task_leases_ttl_positive CHECK (ttl_seconds > 0)"
    )
    op.execute(
        "ALTER TABLE task_leases ADD COLUMN budget_spent_before integer"
        " CONSTRAINT ck_task_leases_spent_not_negative CHECK (budget_spent_before >= 0)"
    )
    cols = ", ".join(LEASE_COLUMNS_ADDED)
    op.execute("ALTER TABLE task_leases ADD COLUMN touched_at timestamptz")
    op.execute(f"GRANT INSERT ({cols}), UPDATE ({cols}) ON TABLE task_leases TO mycelium_app")
    op.execute(
        f"GRANT UPDATE ({', '.join(LEASE_COLUMNS_UPDATED)}) ON TABLE task_leases TO mycelium_app"
    )
    op.execute(_KEEP_ALIVE)
    op.execute(_HOLDER_NAME)
    op.execute(_LEASE_LOST)
    op.execute(_REFUSE)
    for name, args in _FUNCTIONS:
        op.execute(f"GRANT EXECUTE ON FUNCTION {name}({args}) TO mycelium_app")
    op.execute(_GUARD_TASKS)
    op.execute(
        "CREATE TRIGGER trg_tasks_lease_lost BEFORE UPDATE OR DELETE ON tasks "
        "FOR EACH ROW EXECUTE FUNCTION tasks_lease_lost()"
    )
    for table in _ONE_TASK_TABLES:
        op.execute(_GUARD_ONE_TASK.format(table=table))
        op.execute(
            f"CREATE TRIGGER trg_{table}_lease_lost BEFORE INSERT OR UPDATE OR DELETE "
            f"ON {table} FOR EACH ROW EXECUTE FUNCTION {table}_lease_lost()"
        )
    op.execute(_GUARD_DEPENDENCIES)
    op.execute(
        "CREATE TRIGGER trg_task_dependencies_lease_lost "
        "BEFORE INSERT OR UPDATE OR DELETE ON task_dependencies "
        "FOR EACH ROW EXECUTE FUNCTION task_dependencies_lease_lost()"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP TRIGGER trg_task_dependencies_lease_lost ON task_dependencies")
    op.execute("DROP FUNCTION task_dependencies_lease_lost()")
    for table in reversed(_ONE_TASK_TABLES):
        op.execute(f"DROP TRIGGER trg_{table}_lease_lost ON {table}")
        op.execute(f"DROP FUNCTION {table}_lease_lost()")
    op.execute("DROP TRIGGER trg_tasks_lease_lost ON tasks")
    op.execute("DROP FUNCTION tasks_lease_lost()")
    for name, args in reversed(_FUNCTIONS):
        op.execute(f"DROP FUNCTION {name}({args})")
    op.execute("ALTER TABLE task_leases DROP COLUMN touched_at")
    op.execute("ALTER TABLE task_leases DROP COLUMN budget_spent_before")
    op.execute("ALTER TABLE task_leases DROP COLUMN ttl_seconds")
