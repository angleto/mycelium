"""A workflow state says whether a task in it has been started (task 47f6a1d0,
docs/adr/0113).

``workflow_states.awaits_start``
    True where a task has not been started yet. Before this revision "not
    started" was read as "in the initial state", in the two places where it
    decides something: the pull, which applies the readiness gate only when
    it pulls from the initial state, and the start-to-start predicate, which
    counts a predecessor as started once it has left the initial state. A
    state between ``todo`` and ``in_progress`` (``ready``, a specification
    approved and not yet worked on) would have released both: a runner
    pulling from it would take a task whose predecessor is unfinished, and
    moving a predecessor into it would release its start-to-start
    successors.

    Backfilled equal to ``is_initial``, so every workflow behaves exactly as
    before until a state is marked.

Two CHECK constraints hold what the theory proves (theory/Pull.sym,
AWAITS_NEVER_CLOSES):

- ``is_initial`` implies ``awaits_start``. Otherwise a task would be started
  at birth and would release its start-to-start successors.
- An ``awaits_start`` state never ``closes_work``. Otherwise entering it
  would end work that was never started, and realignment, which falls back
  to the initial state, could close work (theory/Close.sym,
  REALIGN_NEVER_CLOSES).

A workflow whose initial state closes work satisfies neither once
backfilled. Such a workflow means a task is born finished, and nothing in
the application creates one. The upgrade refuses to run while one exists,
and names it, rather than choosing for its owner which of the two flags is
wrong.

``task_held_back_by(task)``, ``tasks_start_guard()`` and ``trg_tasks_start_guard``
    A model does not start a task that a dependency holds back. A task is
    in work in a state that neither awaits a start nor is terminal, and a
    model starts it in either of two ways, both refused while it is held
    back:

    - it moves the task into work from a state that is not work: one that
      awaits a start, or a terminal one. A terminal state counts because a
      model would otherwise start in two moves, first dropping the task
      into a terminal state that does not close work (admitted: dropping is
      not starting) and then reopening it into work (second verification
      of task 47f6a1d0, F1);
    - it writes ``actual_start`` on a task that is not in work. The
      start-to-start predicate counts that write as a start, so it released
      the task's start-to-start successors with the task itself still held
      back (same verification, F3). A terminal state counts here too:
      otherwise the stamp, written while the task sits in ``dropped``,
      would still count once a reopen took it back to a state that awaits
      a start (theory/Pull.sym, HELD_STAYS_UNSTARTED).

    A move between two states of work is not a start, and a move into a
    terminal state is admitted: dropping a task is not starting it, and
    closing one is the close guard's question. The rule is in the
    database, as the rules of 0062 are, because every door that moves a
    task or stamps its start writes ``tasks``: ``set_state`` (and the pull
    with ``transition_to``, the Telegram turn and ``agent_run``, which call
    it), ``realign_state``, the schedule writers, the timer, and a door
    written later. ``tasks.set_state`` gives the readable answer first. A
    person is not stopped. The predicate "held back" is
    ``readiness.holds_back`` written in SQL, with ``awaits_start`` where it
    read ``is_initial``; ``test_start_guard_agrees_with_readiness`` holds the
    two copies equal.

``edge_holds_out_of_work(pred, succ, type)``, ``task_holds_out_of_work(pred)``,
``task_dependencies_release_guard()`` and ``tasks_release_guard()``
    Nor does a model end a hold on a task that has not started: removing
    or changing the dependency, deleting the predecessor, or moving the
    predecessor into a terminal state that does not close work. None of
    these starts the held-back task, and each made it no longer held back,
    so a model released it and then started it (second verification of
    task 47f6a1d0, F2; Angelo chose to close them rather than narrow the
    claim). The successor counts as not started in a state out of work, one
    that awaits a start or a terminal one, as for the start itself. A
    predecessor that ends its work through a state that closes it is
    finished, which is what the hold waits for: the close guard judges that
    move. A person is not stopped.

    A successor in the bin still counts as held. Skipping it let a model
    put the successor in the bin, remove the edge or delete the
    predecessor, restore the successor and start it (fourth verification of
    task 47f6a1d0, G2 and G3). The cost: while a held successor sits in the
    bin, a model leaves its edge and its predecessor alone, as it would if
    the successor were not in the bin.

``tasks_delete_hold_note()``, ``tasks_delete_hold_check()``
    A hard delete of the predecessor ends the hold through the edge's ON
    DELETE CASCADE, and inside the cascade the predecessor row is already
    gone, so the edge's trigger cannot tell a predecessor that held the
    successor back from one that had finished (same verification, G1). The
    judgement is therefore taken before the row goes: a BEFORE DELETE
    trigger notes the successors the predecessor holds back, in a
    transaction-local setting, and a constraint trigger deferred to the
    commit refuses if any of them still exists. Deferred because one
    statement that deletes both ends, emptying the bin or purging a
    project, deletes them in an order nobody chooses: judged row by row, the
    same purge would pass or fail by that order. At the commit a successor
    deleted with its predecessor is gone and releases nothing.

``create_default_workflow``
    The default workflow a new workspace is born with marks its initial
    state as awaiting a start, which the first CHECK requires. The function
    is the one of 0029 with that one column added; the downgrade restores
    0029's.

No task moves, and the migration arms no caller, so the triggers that
judge a move by its caller (0062, 0063) have nothing to judge.

Revision ID: 0088
Revises: 0085
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0088"
down_revision: str | None = "0085"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# The predecessors that hold the task back follow a fixed prefix, which the
# application reads back into its refusal (``db._refusal_from_trigger``).
_HELD_BACK_BY = """
CREATE FUNCTION task_held_back_by(task uuid) RETURNS text
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $fn$
    SELECT string_agg(p.id::text, ',' ORDER BY p.id)
      FROM task_dependencies d
      JOIN tasks p ON p.id = d.predecessor_id
      JOIN workflow_states ps ON ps.id = p.state_id
     WHERE d.successor_id = task
       AND p.deleted_at IS NULL
       AND ((d.type = 'FS' AND NOT ps.is_terminal)
            OR (d.type = 'SS' AND p.actual_start IS NULL
                AND ps.awaits_start AND NOT ps.is_terminal))
$fn$
"""

# Whether the edge pred -> succ of this type holds succ back while succ has
# not started: the predicate of ``task_held_back_by`` for one edge, with the
# successor out of work (awaiting a start, or terminal), in the bin or not.
_EDGE_HOLDS = """
CREATE FUNCTION edge_holds_out_of_work(pred uuid, succ uuid, kind text) RETURNS boolean
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $fn$
    SELECT EXISTS (
        SELECT 1
          FROM tasks p
          JOIN workflow_states ps ON ps.id = p.state_id
          JOIN tasks s ON s.id = succ
          JOIN workflow_states ss ON ss.id = s.state_id
         WHERE p.id = pred
           AND p.deleted_at IS NULL
           AND (ss.awaits_start OR ss.is_terminal)
           AND ((kind = 'FS' AND NOT ps.is_terminal)
                OR (kind = 'SS' AND p.actual_start IS NULL
                    AND ps.awaits_start AND NOT ps.is_terminal)))
$fn$
"""

# The successors a predecessor holds back that have not started, for the
# refusal to name them.
_TASK_HOLDS = """
CREATE FUNCTION task_holds_out_of_work(pred uuid) RETURNS text
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $fn$
    SELECT string_agg(d.successor_id::text, ',' ORDER BY d.successor_id)
      FROM task_dependencies d
     WHERE d.predecessor_id = pred
       AND edge_holds_out_of_work(d.predecessor_id, d.successor_id, d.type::text)
$fn$
"""

# A model does not remove or change an edge that holds back a successor
# that has not started. An UPDATE that keeps the two ends and the type
# changes nothing the hold reads.
_DEP_RELEASE_GUARD = """
CREATE FUNCTION task_dependencies_release_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF NOT caller_is_model() THEN
        RETURN coalesce(NEW, OLD);
    END IF;
    IF TG_OP = 'UPDATE'
       AND NEW.predecessor_id IS NOT DISTINCT FROM OLD.predecessor_id
       AND NEW.successor_id IS NOT DISTINCT FROM OLD.successor_id
       AND NEW.type IS NOT DISTINCT FROM OLD.type THEN
        RETURN NEW;
    END IF;
    IF edge_holds_out_of_work(OLD.predecessor_id, OLD.successor_id, OLD.type::text) THEN
        RAISE EXCEPTION 'task_hold_release:%', OLD.successor_id USING ERRCODE = 'MW004';
    END IF;
    RETURN coalesce(NEW, OLD);
END
$fn$
"""

# A model does not delete a predecessor, nor move it into a terminal state
# that does not close work, while it holds back a successor that has not
# started.
_TASK_RELEASE_GUARD = """
CREATE FUNCTION tasks_release_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    held text;
BEGIN
    IF NOT caller_is_model() THEN
        RETURN NEW;
    END IF;
    IF NOT (
        (OLD.deleted_at IS NULL AND NEW.deleted_at IS NOT NULL)
        OR (NEW.state_id IS DISTINCT FROM OLD.state_id
            AND EXISTS (SELECT 1 FROM workflow_states s
                         WHERE s.id = NEW.state_id AND s.is_terminal AND NOT s.closes_work)
            AND NOT EXISTS (SELECT 1 FROM workflow_states s
                             WHERE s.id = OLD.state_id AND s.is_terminal))
    ) THEN
        RETURN NEW;
    END IF;
    held := task_holds_out_of_work(OLD.id);
    IF held IS NOT NULL THEN
        RAISE EXCEPTION 'task_hold_release:%', held USING ERRCODE = 'MW004';
    END IF;
    RETURN NEW;
END
$fn$
"""

# The hard delete of a predecessor, judged on the row before it goes: the
# successors it holds back are noted for the commit, which refuses if one
# survives. A person is not stopped, and a model's note is all a person's
# later delete in the same transaction would leave behind.
_HOLD_NOTE_SETTING = "mycelium.hold_release_on_delete"

_TASK_DELETE_NOTE = f"""
CREATE FUNCTION tasks_delete_hold_note() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    held text;
    noted text;
BEGIN
    IF NOT caller_is_model() THEN
        RETURN OLD;
    END IF;
    held := task_holds_out_of_work(OLD.id);
    IF held IS NOT NULL THEN
        noted := coalesce(current_setting('{_HOLD_NOTE_SETTING}', true), '');
        PERFORM set_config('{_HOLD_NOTE_SETTING}',
                           CASE WHEN noted = '' THEN held ELSE noted || ',' || held END,
                           true);
    END IF;
    RETURN OLD;
END
$fn$
"""

_TASK_DELETE_CHECK = f"""
CREATE FUNCTION tasks_delete_hold_check() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    noted text := coalesce(current_setting('{_HOLD_NOTE_SETTING}', true), '');
    left_held text;
BEGIN
    IF noted = '' THEN
        RETURN NULL;
    END IF;
    SELECT string_agg(t.id::text, ',' ORDER BY t.id) INTO left_held
      FROM tasks t
     WHERE t.id = ANY(string_to_array(noted, ',')::uuid[]);
    IF left_held IS NOT NULL THEN
        RAISE EXCEPTION 'task_hold_release:%', left_held USING ERRCODE = 'MW004';
    END IF;
    RETURN NULL;
END
$fn$
"""

_START_GUARD = """
CREATE FUNCTION tasks_start_guard() RETURNS trigger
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
    END IF;
    RETURN NEW;
END
$fn$
"""


_DEFAULT_WORKFLOW = """
CREATE OR REPLACE FUNCTION public.create_default_workflow(p_org uuid) RETURNS uuid
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
    DECLARE
      v_wf uuid;
      s_todo uuid;
      s_prog uuid;
      s_done uuid;
    BEGIN
      SELECT id INTO v_wf FROM workflow_defs
        WHERE org_id = p_org AND is_default LIMIT 1;
      IF v_wf IS NOT NULL THEN
        RETURN v_wf;
      END IF;
      INSERT INTO workflow_defs (org_id, name, is_default)
        VALUES (p_org, 'Default', true) RETURNING id INTO v_wf;
      INSERT INTO workflow_states (org_id, workflow_id, name, ord,
                                   is_initial, is_terminal, closes_work, awaits_start)
        VALUES (p_org, v_wf, 'todo', 1, true, false, false, true)
        RETURNING id INTO s_todo;
      INSERT INTO workflow_states (org_id, workflow_id, name, ord,
                                   is_initial, is_terminal, closes_work)
        VALUES (p_org, v_wf, 'in_progress', 2, false, false, false)
        RETURNING id INTO s_prog;
      INSERT INTO workflow_states (org_id, workflow_id, name, ord,
                                   is_initial, is_terminal, closes_work)
        VALUES (p_org, v_wf, 'done', 3, false, true, true)
        RETURNING id INTO s_done;
      INSERT INTO workflow_transitions
        (org_id, workflow_id, from_state_id, to_state_id)
      VALUES
        (p_org, v_wf, s_todo, s_prog),
        (p_org, v_wf, s_prog, s_done),
        (p_org, v_wf, s_prog, s_todo),
        (p_org, v_wf, s_done, s_prog);
      RETURN v_wf;
    END
    $$;
"""

_DEFAULT_WORKFLOW_0029 = """
CREATE OR REPLACE FUNCTION public.create_default_workflow(p_org uuid) RETURNS uuid
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
    DECLARE
      v_wf uuid;
      s_todo uuid;
      s_prog uuid;
      s_done uuid;
    BEGIN
      SELECT id INTO v_wf FROM workflow_defs
        WHERE org_id = p_org AND is_default LIMIT 1;
      IF v_wf IS NOT NULL THEN
        RETURN v_wf;
      END IF;
      INSERT INTO workflow_defs (org_id, name, is_default)
        VALUES (p_org, 'Default', true) RETURNING id INTO v_wf;
      INSERT INTO workflow_states (org_id, workflow_id, name, ord,
                                   is_initial, is_terminal, closes_work)
        VALUES (p_org, v_wf, 'todo', 1, true, false, false)
        RETURNING id INTO s_todo;
      INSERT INTO workflow_states (org_id, workflow_id, name, ord,
                                   is_initial, is_terminal, closes_work)
        VALUES (p_org, v_wf, 'in_progress', 2, false, false, false)
        RETURNING id INTO s_prog;
      INSERT INTO workflow_states (org_id, workflow_id, name, ord,
                                   is_initial, is_terminal, closes_work)
        VALUES (p_org, v_wf, 'done', 3, false, true, true)
        RETURNING id INTO s_done;
      INSERT INTO workflow_transitions
        (org_id, workflow_id, from_state_id, to_state_id)
      VALUES
        (p_org, v_wf, s_todo, s_prog),
        (p_org, v_wf, s_prog, s_done),
        (p_org, v_wf, s_prog, s_todo),
        (p_org, v_wf, s_done, s_prog);
      RETURN v_wf;
    END
    $$;
"""


def upgrade() -> None:
    # Same lock budget as 0029 and 0060: the column has a constant default,
    # so this is a catalog change that queues behind open readers.
    op.execute("SET LOCAL lock_timeout = '10s'")
    born_finished = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT d.org_id, d.name, s.name FROM workflow_states s "
                "JOIN workflow_defs d ON d.id = s.workflow_id "
                "WHERE s.is_initial AND s.closes_work ORDER BY d.org_id, d.name"
            )
        )
        .all()
    )
    if born_finished:
        listed = "; ".join(
            f"workspace {o}, workflow {w!r}, state {s!r}" for o, w, s in born_finished
        )
        raise RuntimeError(
            "0088: an initial state that closes work cannot await a start. Its owner decides "
            f"which flag is wrong, then the migration runs: {listed}"
        )
    op.add_column(
        "workflow_states",
        sa.Column("awaits_start", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.execute("UPDATE workflow_states SET awaits_start = is_initial")
    op.create_check_constraint(
        op.f("ck_workflow_states_initial_awaits_start"),
        "workflow_states",
        "NOT is_initial OR awaits_start",
    )
    op.create_check_constraint(
        op.f("ck_workflow_states_awaiting_never_closes"),
        "workflow_states",
        "NOT (awaits_start AND closes_work)",
    )
    op.execute(_DEFAULT_WORKFLOW)
    op.execute(_HELD_BACK_BY)
    # Default privileges revoke EXECUTE from PUBLIC: the trigger runs as the
    # caller, so the app role is granted the predicate, as 0062 does.
    op.execute("GRANT EXECUTE ON FUNCTION task_held_back_by(uuid) TO mycelium_app")
    op.execute(_START_GUARD)
    op.execute(
        "CREATE TRIGGER trg_tasks_start_guard BEFORE UPDATE OF state_id, actual_start ON tasks "
        "FOR EACH ROW EXECUTE FUNCTION tasks_start_guard()"
    )
    op.execute(_EDGE_HOLDS)
    op.execute(_TASK_HOLDS)
    op.execute("GRANT EXECUTE ON FUNCTION edge_holds_out_of_work(uuid, uuid, text) TO mycelium_app")
    op.execute("GRANT EXECUTE ON FUNCTION task_holds_out_of_work(uuid) TO mycelium_app")
    op.execute(_DEP_RELEASE_GUARD)
    op.execute(
        "CREATE TRIGGER trg_task_dependencies_release_guard "
        "BEFORE UPDATE OR DELETE ON task_dependencies "
        "FOR EACH ROW EXECUTE FUNCTION task_dependencies_release_guard()"
    )
    op.execute(_TASK_RELEASE_GUARD)
    op.execute(
        "CREATE TRIGGER trg_tasks_release_guard BEFORE UPDATE OF deleted_at, state_id ON tasks "
        "FOR EACH ROW EXECUTE FUNCTION tasks_release_guard()"
    )
    op.execute(_TASK_DELETE_NOTE)
    op.execute(
        "CREATE TRIGGER trg_tasks_delete_hold_note BEFORE DELETE ON tasks "
        "FOR EACH ROW EXECUTE FUNCTION tasks_delete_hold_note()"
    )
    op.execute(_TASK_DELETE_CHECK)
    # The WHEN keeps the deferred queue empty unless a model's delete noted
    # a hold: emptying a large bin queues nothing otherwise.
    op.execute(
        "CREATE CONSTRAINT TRIGGER trg_tasks_delete_hold_check AFTER DELETE ON tasks "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
        f"WHEN (coalesce(current_setting('{_HOLD_NOTE_SETTING}', true), '') <> '') "
        "EXECUTE FUNCTION tasks_delete_hold_check()"
    )


def downgrade() -> None:
    # The upgrade's budget: dropping the trigger and the column takes the
    # same locks on ``tasks`` and ``workflow_states`` that adding them did.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP TRIGGER trg_tasks_delete_hold_check ON tasks")
    op.execute("DROP FUNCTION tasks_delete_hold_check()")
    op.execute("DROP TRIGGER trg_tasks_delete_hold_note ON tasks")
    op.execute("DROP FUNCTION tasks_delete_hold_note()")
    op.execute("DROP TRIGGER trg_tasks_release_guard ON tasks")
    op.execute("DROP FUNCTION tasks_release_guard()")
    op.execute("DROP TRIGGER trg_task_dependencies_release_guard ON task_dependencies")
    op.execute("DROP FUNCTION task_dependencies_release_guard()")
    op.execute("DROP FUNCTION task_holds_out_of_work(uuid)")
    op.execute("DROP FUNCTION edge_holds_out_of_work(uuid, uuid, text)")
    op.execute("DROP TRIGGER trg_tasks_start_guard ON tasks")
    op.execute("DROP FUNCTION tasks_start_guard()")
    op.execute("DROP FUNCTION task_held_back_by(uuid)")
    op.execute(_DEFAULT_WORKFLOW_0029)
    op.drop_constraint(
        op.f("ck_workflow_states_awaiting_never_closes"), "workflow_states", type_="check"
    )
    op.drop_constraint(
        op.f("ck_workflow_states_initial_awaits_start"), "workflow_states", type_="check"
    )
    op.drop_column("workflow_states", "awaits_start")
