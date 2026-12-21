"""While an escalation waits, a model neither splits the task nor reschedules
it (task bbc79ac7, round 2; docs/adr/0104, amendment of 2026-12-14).

Migration 0093 held the waiting task's own row, its checklist, tags,
collaborators and dependencies. The verification of that round (comment
bc8fc0b7 on the task) found four writes a model still made on a task with
an open escalation, each admitted on 2.6 at d37414b1: it created a child
under it, moved another task under it, made it recurring and pinned a
participant on it. Children are how a task is split here, so a model could
still ask the person whether to split the task and split it meanwhile.

``tasks_waiting_guard`` (replaced, and now also BEFORE INSERT)
    A model's write is refused when it changes which live tasks have a
    waiting task as their parent: a child inserted under it, a task moved
    in or out, a child soft-deleted, restored or deleted. A child is
    "live" while its ``deleted_at`` is NULL, so the bin is outside the set
    and a move into or out of the bin changes it. The child's other
    columns stay open: work on a part of the task is not a change of what
    the person decides on. The rest of the body is 0093's, unchanged.

``task_participants_waiting_guard``
    The one-task guard of 0093, on the participants of an appointment.

``task_recurrences_waiting_guard``
    The rule of the recurrence is held: inserting or deleting it, and an
    UPDATE of ``freq``, ``interval``, ``until`` or ``task_id``, or one that
    reactivates it. Its schedule stays open, because a spawn moves it
    (``notifications.spawn_due`` advances ``next_run``, stamps
    ``last_spawned_at`` and deactivates past ``until``) and a model's spawn
    of every due recurrence would fail on one waiting template if it were
    held. ``next_run`` moves forward only: a spawn never moves it back.

What this does not cover: a model may still postpone the next occurrence
of a waiting recurring task, by moving ``next_run`` forward without a
spawn (``create_recurrence`` with the same rule), because the database
cannot tell that write from a spawn's. The occurrences a spawn creates
copy the waiting task's content as it stands; they are new tasks, not
children. The trust boundary is 0062's (``caller_is_model``).

Revision ID: 0095
Revises: 0094
Create Date: 2026-12-14
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0095"
down_revision: str | None = "0094"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# The live children of a waiting task, judged first; then 0093's body.
_GUARD_TASKS = """
CREATE OR REPLACE FUNCTION tasks_waiting_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    why text;
    old_parent uuid;
    new_parent uuid;
BEGIN
    IF NOT caller_is_model() THEN
        RETURN coalesce(NEW, OLD);
    END IF;
    IF TG_OP IN ('UPDATE', 'DELETE') AND OLD.deleted_at IS NULL THEN
        old_parent := OLD.parent_task_id;
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') AND NEW.deleted_at IS NULL THEN
        new_parent := NEW.parent_task_id;
    END IF;
    IF old_parent IS DISTINCT FROM new_parent THEN
        why := coalesce(task_waiting_reason(old_parent), task_waiting_reason(new_parent));
        IF why IS NOT NULL THEN
            RAISE EXCEPTION 'task_escalated:%', why USING ERRCODE = 'MW001';
        END IF;
    END IF;
    IF TG_OP = 'INSERT' THEN
        RETURN NEW;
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

# 0093's guard for a table of one task, for the participants.
_GUARD_PARTICIPANTS = """
CREATE FUNCTION task_participants_waiting_guard() RETURNS trigger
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

# The rule held, the schedule a spawn moves left open (the docstring).
_GUARD_RECURRENCES = """
CREATE FUNCTION task_recurrences_waiting_guard() RETURNS trigger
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
    IF why IS NULL THEN
        RETURN coalesce(NEW, OLD);
    END IF;
    IF TG_OP = 'UPDATE'
       AND (to_jsonb(NEW) - 'next_run' - 'last_spawned_at' - 'active' - 'version' - 'updated_at')
           IS NOT DISTINCT FROM
           (to_jsonb(OLD) - 'next_run' - 'last_spawned_at' - 'active' - 'version' - 'updated_at')
       AND NEW.next_run >= OLD.next_run
       AND (NEW.active = OLD.active OR NOT NEW.active) THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'task_escalated:%', why USING ERRCODE = 'MW001';
END
$fn$
"""

_NEW_TABLES = ("task_participants", "task_recurrences")


def upgrade() -> None:
    # Same lock budget as 0062 and 0093.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(_GUARD_TASKS)
    op.execute("DROP TRIGGER trg_tasks_waiting_guard ON tasks")
    op.execute(
        "CREATE TRIGGER trg_tasks_waiting_guard BEFORE INSERT OR UPDATE OR DELETE ON tasks "
        "FOR EACH ROW EXECUTE FUNCTION tasks_waiting_guard()"
    )
    op.execute(_GUARD_PARTICIPANTS)
    op.execute(_GUARD_RECURRENCES)
    for table in _NEW_TABLES:
        op.execute(
            f"CREATE TRIGGER trg_{table}_waiting_guard BEFORE INSERT OR UPDATE OR DELETE "
            f"ON {table} FOR EACH ROW EXECUTE FUNCTION {table}_waiting_guard()"
        )


# 0093's body, restored as it was.
_GUARD_TASKS_0093 = """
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


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    for table in reversed(_NEW_TABLES):
        op.execute(f"DROP TRIGGER trg_{table}_waiting_guard ON {table}")
        op.execute(f"DROP FUNCTION {table}_waiting_guard()")
    op.execute("DROP TRIGGER trg_tasks_waiting_guard ON tasks")
    op.execute(
        "CREATE TRIGGER trg_tasks_waiting_guard BEFORE UPDATE OR DELETE ON tasks "
        "FOR EACH ROW EXECUTE FUNCTION tasks_waiting_guard()"
    )
    op.execute(_GUARD_TASKS_0093)
