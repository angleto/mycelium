"""The rounds only a person may close, as one relation the list of what
waits for a person joins instead of asking task by task (task c3e6584f,
docs/adr/0104).

Before this revision the definition was the body of the function
``task_round_needs_person(task, round)`` (migration 0062), and the list of
what waits for a person called it on every task of the workspace: the
planner does not inline it (its ``SET search_path``, and a body with a
subquery), so no index narrowed the scan. Measured with EXPLAIN (ANALYZE,
BUFFERS) on PostgreSQL 16, one workspace with 120 tasks waiting (100 for
their round, 20 for an escalation) and 400 rounds with a move of an
unattributed model: a page and the count each took about 50 ms at 2,000
tasks, 490 ms at 20,000 and 6.4 s at 200,000 (five moves a task). After
it, 4 to 6 ms at each of the three, reading 1,500 to 2,300 buffers, the
difference being the depth of the indexes (figures in the commit).

``task_moves.needs_person``
    Whether the move is the kind that leaves its round to a person: a
    model's move, not out of a checking station, holding nothing, for a
    principal nobody named. The condition is written here and nowhere else.
    A stored generated column rather than an expression repeated in a view
    and in an index predicate, for two reasons. The planner's statistics
    of one boolean column are exact, where the four columns' selectivities
    multiplied as if independent estimated 205,351 moves for 400, and at
    200,000 tasks it launched parallel workers to read them (24 ms instead
    of 5). And the predicate of the partial index below is the column, so
    the condition cannot drift between the index and the view. The
    database computes it on every insert and on the update a foreign key
    makes (a worker deleted empties ``worker_id``, and the move becomes one
    nobody can attribute, as the function read it before). Nobody writes
    it: a generated column refuses a value, and the application's insert
    privileges (migration 0063) do not name it.

``ix_task_moves_needs_person``
    ``task_moves(org_id, task_id, work_round)`` restricted to those moves.
    The list reads only them, and only its own workspace's: the full index
    on ``(task_id, work_round)`` would make it read every move.

``task_rounds_needing_person`` (view)
    The rounds, per task, in which such a move happened: the one relation
    the services join (``task_leases.round_needs_person``) and the trigger
    on ``tasks`` reads, through ``task_round_needs_person``, whose body is
    now a lookup in it. ``security_invoker``, so the row-level security of
    ``task_moves`` binds whoever reads it, as it bound the function.

Adding a stored generated column rewrites ``task_moves`` under an ACCESS
EXCLUSIVE lock: on the bench, 1,000,000 moves took about 13 s on a quiet
host and over 15 minutes on one with a load average near 250, during which
moves of tasks wait. The lock is asked for within ``lock_timeout``, so the
migration fails rather than queue behind a long reader.

Revision ID: 0075
Revises: 0074
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0075"
down_revision: str | None = "0074"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NEEDS_PERSON = """
ALTER TABLE task_moves ADD COLUMN needs_person boolean NOT NULL GENERATED ALWAYS AS (
    NOT from_station
    AND mover_class IN ('agent', 'mediated')
    AND worker_id IS NULL
    AND NOT principal_named
) STORED
"""

_ROUNDS_VIEW = """
CREATE VIEW task_rounds_needing_person WITH (security_invoker = true) AS
SELECT m.task_id, m.work_round
  FROM task_moves m
 WHERE m.needs_person
"""

_ROUND_NEEDS_PERSON = """
CREATE OR REPLACE FUNCTION task_round_needs_person(task uuid, round integer) RETURNS boolean
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $fn$
    SELECT EXISTS (
        SELECT 1 FROM task_rounds_needing_person r
         WHERE r.task_id = task AND r.work_round = round)
$fn$
"""

# Migration 0062's body, which the downgrade puts back.
_ROUND_NEEDS_PERSON_0062 = """
CREATE OR REPLACE FUNCTION task_round_needs_person(task uuid, round integer) RETURNS boolean
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $fn$
    SELECT EXISTS (
        SELECT 1 FROM task_moves m
         WHERE m.task_id = task AND m.work_round = round
           AND NOT m.from_station
           AND m.mover_class IN ('agent', 'mediated')
           AND m.worker_id IS NULL
           AND NOT m.principal_named)
$fn$
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(_NEEDS_PERSON)
    op.execute(
        "CREATE INDEX ix_task_moves_needs_person ON task_moves (org_id, task_id, work_round) "
        "WHERE needs_person"
    )
    op.execute(_ROUNDS_VIEW)
    op.execute("GRANT SELECT ON task_rounds_needing_person TO mycelium_app")
    op.execute(_ROUND_NEEDS_PERSON)
    # The column's statistics are what the planner sizes the join by.
    op.execute("ANALYZE task_moves")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(_ROUND_NEEDS_PERSON_0062)
    op.execute("DROP VIEW task_rounds_needing_person")
    op.execute("DROP INDEX ix_task_moves_needs_person")
    op.execute("ALTER TABLE task_moves DROP COLUMN needs_person")
