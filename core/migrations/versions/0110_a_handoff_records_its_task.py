"""A handoff records the task it hands off (task 210eddd0).

``work_handoff_bases.task_id``, written by ``work_handoff.write`` with the
rest of the row. A handoff is a part of a note linked to its task, and a note
is linked to as many tasks as link it: two tasks working from one design note
both wrote their handoffs into it, and each read back the one written last,
which also let a model leave one task with the other's handoff.

The rows already there are attributed from what was recorded at the time,
and left nobody's where nothing recorded says whose they are:

- the part's note linked as ``artifact`` to one task alone: that task;
- linked to several: the one among them whose lease the worker that created
  the part (the activity row of the creation) held at that instant, when
  exactly one was. The activity row of the creation names the note and the
  position, never the task, so it cannot say more by itself.

A worker that held the leases of several of the note's tasks at once and
wrote their handoffs one after the other leaves its handoffs unattributed:
the order of its writes and of its moves is a guess, and a guess is what this
corrects. Such a handoff stays a readable part and is no task's handoff;
whoever works the task next writes one of its own.

Handoffs written before migration 0105, and parts given the shape by hand,
have no row here: they are read as the handoff of the task only when their
note is linked to it alone, which the service decides at the read.

No grant changes: the application inserts the column with the row, and never
updates it.

Revision ID: 0110
Revises: 0109
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision: str = "0110"
down_revision: str | None = "0109"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "work_handoff_bases"


# The attribution of the rows already there, as the module docstring states
# it. Its own name so a test runs it against real rows.
BACKFILL = f"""
WITH linked AS (
    SELECT b.id AS basis_id, l.task_id, p.id AS part_id
    FROM {_TABLE} b
    JOIN note_part p ON p.id = b.part_id
    JOIN note_task_link l ON l.note_id = p.note_id AND l.kind = 'artifact'
),
alone AS (
    SELECT basis_id, (array_agg(task_id))[1] AS task_id
    FROM linked
    GROUP BY basis_id
    HAVING count(DISTINCT task_id) = 1
),
held AS (
    SELECT k.basis_id, (array_agg(DISTINCT k.task_id))[1] AS task_id
    FROM linked k
    JOIN activity_log a
      ON a.entity = 'note_part' AND a.entity_id = k.part_id
     AND a.action = 'create' AND a.worker_id IS NOT NULL
    JOIN task_leases t
      ON t.task_id = k.task_id AND t.holder_worker_id = a.worker_id
     AND t.acquired_at <= a.ts
     AND (t.released_at IS NULL OR t.released_at >= a.ts)
    WHERE k.basis_id NOT IN (SELECT basis_id FROM alone)
    GROUP BY k.basis_id
    HAVING count(DISTINCT k.task_id) = 1
),
attributed AS (
    SELECT basis_id, task_id FROM alone
    UNION ALL
    SELECT basis_id, task_id FROM held
)
UPDATE {_TABLE} b
SET task_id = attributed.task_id
FROM attributed
WHERE b.id = attributed.basis_id AND b.task_id IS NULL
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(_TABLE, sa.Column("task_id", PG_UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        f"fk_{_TABLE}_task_id", _TABLE, "tasks", ["task_id"], ["id"], ondelete="SET NULL"
    )
    op.create_index(f"ix_{_TABLE}_task_id", _TABLE, ["task_id"])
    op.execute(BACKFILL)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_index(f"ix_{_TABLE}_task_id", table_name=_TABLE)
    op.drop_constraint(f"fk_{_TABLE}_task_id", _TABLE, type_="foreignkey")
    op.drop_column(_TABLE, "task_id")
