"""The moves of a workspace's workers are found by workspace.

What waits for a person is read through ``task_rounds_needing_person``,
whose second half joins the moves made by workers to the hosted ones
(``task_principal_work``). The only index on those moves led with the
worker, so when the planner chose to read them from the moves' side it read
the worker moves of every workspace of the installation and row-level
security threw the others' away: 1,784 rows read for none kept, measured
on 2026-12-21 on a workspace whose list had 30 tasks. No row of another
workspace was ever returned; the cost of the list followed the installation
and not what waits in the workspace.

``ix_task_moves_worker_principal`` holds the same moves that half of the
view reads, by workspace and then by worker, so both ways of joining stay
inside the workspace. ``ix_task_moves_worker_moved_at`` stays: it is read
by worker and time (a worker's own history).

Revision ID: 0111
Revises: 0110
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0111"
down_revision: str | None = "0110"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The lock is short (a partial index over the moves of workers) but asked
    # for within a bound, so the migration fails rather than queue behind a
    # long reader while every move of a task waits behind it.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        "CREATE INDEX ix_task_moves_worker_principal"
        " ON task_moves (org_id, worker_id, task_id, work_round, principal_identity_id)"
        " WHERE worker_id IS NOT NULL AND NOT from_station AND principal_identity_id IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP INDEX ix_task_moves_worker_principal")
