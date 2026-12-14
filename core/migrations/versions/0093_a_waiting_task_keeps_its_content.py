"""While an escalation waits, a model writes nothing on the task but comments
(task bbc79ac7, docs/adr/0104, amendment of 2026-12-14).

The triggers of migration 0062 refuse a model only the acts that take a
waiting task out of the person's hands: a move, a delete, an archive or a
restore, a new round, a change of project, a take or a renewal. They left the
task's content open. Measured on 2.6 (round 6 of task 6568cd4d): an agent
escalated with reason ``scope``, proposal "drop it", then PATCHed the
description of the waiting task, and the answer was 200. A scope or spec
escalation asks the person about the description and the acceptance, so the
agent could ask whether to cut the task and cut it meanwhile.

``tasks_waiting_guard`` (replaced)
    While an escalation of the task is open, a model's UPDATE is refused
    unless the row is the same as before but for the columns a write moves
    without changing what the task asks: ``version``, ``updated_at``, and
    ``actual_start``, the earliest-wins marker a time entry stamps (the time
    a model records stays open, below; a model starting a task a dependency
    holds back by that stamp is judged by 0088's start guard).
    The comparison is of the whole row minus those two, so a column added
    later is held by default and freeing one is a decision written here.
    That is the shape of a paused graph in the agent frameworks this was
    compared with, whose whole state is held until the pause is answered;
    unlike them, the hold is in the store, so it binds every writer, not
    only the run that paused. The rule of 0062 for a round only a person
    may close is kept as it was.

``task_tags_waiting_guard`` (replaced)
    Every tag of a waiting task, not only its project: a tag is how a task
    is classified and found, which is part of what the person decides on.

``task_checklist_items_waiting_guard``, ``task_collaborators_waiting_guard``
    The checklist is the acceptance in pieces; the collaborators, like the
    assignee, are who does the work.

``task_dependencies_waiting_guard``
    An edge whose predecessor or successor waits: adding, removing or
    retyping it changes what the waiting task waits for, or what waits for
    it. A cascade from a model's hard delete of the other end reaches it
    and is refused with the same refusal.

What stays open to a model while the task waits: comments (how it answers
the person) and their attachments, the possession it gives back
(``released_at``, 0062), links to notes and between tasks, reminders,
and the time it records. A person and the system are not judged: the
person resolves a scope or spec escalation by editing, and ADR-0112 keeps
the person's session the person's, with no second step.

What this does not cover: the rule trusts the session's settings to say
who is calling, as every rule of 0062 does (``caller_is_model``); a caller
running SQL as the application role arms the settings it likes. A model
deleting a tag or a task related to a waiting task is refused through the
cascade, though it did not aim at the waiting task.

Revision ID: 0093
Revises: 0092
Create Date: 2026-12-14
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0093"
down_revision: str | None = "0092"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# The one reason an open escalation of the task gives, or NULL: several may
# be open together and any of them holds the task (0062). Called by the
# triggers, which run as the caller.
_WAITING_REASON = """
CREATE FUNCTION task_waiting_reason(task uuid) RETURNS text
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $fn$
    SELECT e.reason FROM task_escalations e
     WHERE e.task_id = task AND e.resolved_at IS NULL
     ORDER BY e.reason
     LIMIT 1
$fn$
"""

# The 0062 body for a round only a person may close, unchanged, after the
# hold on the content. ``version``, ``updated_at`` and ``actual_start`` are
# the columns that move without the task changing. Measured on 2026-12-14
# with only the first two free: 116 of 117 tests of escalation, leases,
# comments, dependencies, checklist and awaits-start passed (the one red
# asserted the rename this forbids); a model's finished time entry dated
# before the task's first start was refused, which is why ``actual_start``
# is free (``test_a_model_records_time_on_a_waiting_task``).
_GUARD_TASKS = """
CREATE OR REPLACE FUNCTION tasks_waiting_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    why text;
BEGIN
    IF NOT caller_is_model() THEN
        RETURN coalesce(NEW, OLD);
    END IF;
    why := task_waiting_reason(OLD.id);
    IF why IS NOT NULL THEN
        IF TG_OP = 'DELETE'
           OR (to_jsonb(NEW) - 'version' - 'updated_at' - 'actual_start')
              IS DISTINCT FROM (to_jsonb(OLD) - 'version' - 'updated_at' - 'actual_start') THEN
            RAISE EXCEPTION 'task_escalated:%', why USING ERRCODE = 'MW001';
        END IF;
        RETURN NEW;
    END IF;
    IF TG_OP = 'UPDATE'
       AND NEW.state_id IS NOT DISTINCT FROM OLD.state_id
       AND NEW.deleted_at IS NOT DISTINCT FROM OLD.deleted_at
       AND NEW.is_archived IS NOT DISTINCT FROM OLD.is_archived
       AND NEW.work_round IS NOT DISTINCT FROM OLD.work_round THEN
        RETURN NEW;
    END IF;
    IF (TG_OP = 'DELETE'
        OR (NEW.deleted_at IS NOT NULL AND OLD.deleted_at IS NULL)
        OR (NEW.is_archived AND NOT OLD.is_archived)
        OR NEW.work_round IS DISTINCT FROM OLD.work_round
        OR EXISTS (SELECT 1 FROM workflow_states s
                    WHERE s.id = NEW.state_id AND s.closes_work))
       AND NOT EXISTS (SELECT 1 FROM workflow_states s
                        WHERE s.id = OLD.state_id AND s.closes_work)
       AND task_round_needs_person(OLD.id, OLD.work_round) THEN
        RAISE EXCEPTION 'task_escalated:round_needs_person' USING ERRCODE = 'MW001';
    END IF;
    RETURN coalesce(NEW, OLD);
END
$fn$
"""

# A row of a table hanging off one task, judged on the old row and the new:
# an UPDATE that re-points ``task_id`` leaves one task and enters another.
_GUARD_ONE_TASK = """
CREATE OR REPLACE FUNCTION {table}_waiting_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    why text;
BEGIN
    IF NOT caller_is_model() THEN
        RETURN coalesce(NEW, OLD);
    END IF;
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        why := task_waiting_reason(OLD.task_id);
    END IF;
    IF why IS NULL AND TG_OP IN ('INSERT', 'UPDATE') THEN
        why := task_waiting_reason(NEW.task_id);
    END IF;
    IF why IS NOT NULL THEN
        RAISE EXCEPTION 'task_escalated:%', why USING ERRCODE = 'MW001';
    END IF;
    RETURN coalesce(NEW, OLD);
END
$fn$
"""

_GUARD_DEPENDENCIES = """
CREATE FUNCTION task_dependencies_waiting_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    why text;
BEGIN
    IF NOT caller_is_model() THEN
        RETURN coalesce(NEW, OLD);
    END IF;
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        why := coalesce(task_waiting_reason(OLD.successor_id),
                        task_waiting_reason(OLD.predecessor_id));
    END IF;
    IF why IS NULL AND TG_OP IN ('INSERT', 'UPDATE') THEN
        why := coalesce(task_waiting_reason(NEW.successor_id),
                        task_waiting_reason(NEW.predecessor_id));
    END IF;
    IF why IS NOT NULL THEN
        RAISE EXCEPTION 'task_escalated:%', why USING ERRCODE = 'MW001';
    END IF;
    RETURN coalesce(NEW, OLD);
END
$fn$
"""

# Tables of one task whose rows are the task's content (the docstring).
# ``task_tags`` keeps the trigger of 0062, whose function is replaced.
_ONE_TASK_TABLES = ("task_tags", "task_checklist_items", "task_collaborators")
_GUARDED_BY_0062 = ("task_tags",)


def upgrade() -> None:
    # Replacing a function and adding row triggers take a lock on each table
    # that queues behind its open readers: same budget as 0062.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(_WAITING_REASON)
    op.execute("GRANT EXECUTE ON FUNCTION task_waiting_reason(uuid) TO mycelium_app")
    op.execute(_GUARD_TASKS)
    for table in _ONE_TASK_TABLES:
        op.execute(_GUARD_ONE_TASK.format(table=table))
        if table in _GUARDED_BY_0062:
            continue
        op.execute(
            f"CREATE TRIGGER trg_{table}_waiting_guard BEFORE INSERT OR UPDATE OR DELETE "
            f"ON {table} FOR EACH ROW EXECUTE FUNCTION {table}_waiting_guard()"
        )
    op.execute(_GUARD_DEPENDENCIES)
    op.execute(
        "CREATE TRIGGER trg_task_dependencies_waiting_guard "
        "BEFORE INSERT OR UPDATE OR DELETE ON task_dependencies "
        "FOR EACH ROW EXECUTE FUNCTION task_dependencies_waiting_guard()"
    )


# The bodies of 0062, restored as they were.
_GUARD_TASKS_0062 = """
CREATE OR REPLACE FUNCTION tasks_waiting_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    why text;
BEGIN
    IF NOT caller_is_model() THEN
        RETURN coalesce(NEW, OLD);
    END IF;
    IF TG_OP = 'UPDATE'
       AND NEW.state_id IS NOT DISTINCT FROM OLD.state_id
       AND NEW.deleted_at IS NOT DISTINCT FROM OLD.deleted_at
       AND NEW.is_archived IS NOT DISTINCT FROM OLD.is_archived
       AND NEW.work_round IS NOT DISTINCT FROM OLD.work_round THEN
        RETURN NEW;
    END IF;
    SELECT e.reason INTO why
      FROM task_escalations e
     WHERE e.task_id = OLD.id AND e.resolved_at IS NULL;
    IF why IS NULL
       AND (TG_OP = 'DELETE'
            OR (NEW.deleted_at IS NOT NULL AND OLD.deleted_at IS NULL)
            OR (NEW.is_archived AND NOT OLD.is_archived)
            OR NEW.work_round IS DISTINCT FROM OLD.work_round
            OR EXISTS (SELECT 1 FROM workflow_states s
                        WHERE s.id = NEW.state_id AND s.closes_work))
       AND NOT EXISTS (SELECT 1 FROM workflow_states s
                        WHERE s.id = OLD.state_id AND s.closes_work)
       AND task_round_needs_person(OLD.id, OLD.work_round) THEN
        why := 'round_needs_person';
    END IF;
    IF why IS NOT NULL THEN
        RAISE EXCEPTION 'task_escalated:%', why USING ERRCODE = 'MW001';
    END IF;
    RETURN coalesce(NEW, OLD);
END
$fn$
"""

_GUARD_TASK_TAGS_0062 = """
CREATE OR REPLACE FUNCTION task_tags_waiting_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    why text;
BEGIN
    IF NOT caller_is_model() THEN
        RETURN coalesce(NEW, OLD);
    END IF;
    IF TG_OP = 'UPDATE'
       AND NEW.task_id IS NOT DISTINCT FROM OLD.task_id
       AND NEW.tag_id IS NOT DISTINCT FROM OLD.tag_id THEN
        RETURN NEW;
    END IF;
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        SELECT e.reason INTO why
          FROM task_escalations e JOIN tags t ON t.id = OLD.tag_id AND t.kind = 'project'
         WHERE e.task_id = OLD.task_id AND e.resolved_at IS NULL;
    END IF;
    IF why IS NULL AND TG_OP IN ('INSERT', 'UPDATE') THEN
        SELECT e.reason INTO why
          FROM task_escalations e JOIN tags t ON t.id = NEW.tag_id AND t.kind = 'project'
         WHERE e.task_id = NEW.task_id AND e.resolved_at IS NULL;
    END IF;
    IF why IS NOT NULL THEN
        RAISE EXCEPTION 'task_escalated:%', why USING ERRCODE = 'MW001';
    END IF;
    RETURN coalesce(NEW, OLD);
END
$fn$
"""


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP TRIGGER trg_task_dependencies_waiting_guard ON task_dependencies")
    op.execute("DROP FUNCTION task_dependencies_waiting_guard()")
    for table in reversed(_ONE_TASK_TABLES):
        if table in _GUARDED_BY_0062:
            continue
        op.execute(f"DROP TRIGGER trg_{table}_waiting_guard ON {table}")
        op.execute(f"DROP FUNCTION {table}_waiting_guard()")
    op.execute(_GUARD_TASK_TAGS_0062)
    op.execute(_GUARD_TASKS_0062)
    op.execute("DROP FUNCTION task_waiting_reason(uuid)")
