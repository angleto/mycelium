"""A handoff records the task it hands off (task 210eddd0, docs/adr/0125).

The task a part is written for is named by the activity row of its creation
(``diff.task_id``, ``note_parts.create_part``), and ``work_handoff`` reads
whose handoff a part is from there and from nowhere else. A creation row
already written does not name it, and the log is append-only, so this adds
beside it a row of its own, action ``attribute``, for each part in the form of
a handoff whose task the records of its writing establish:

- the note was then linked as ``artifact`` to one task alone: that task;
- it was then linked to several, all of them still there: the one whose lease
  the worker that created the part held at that instant, when exactly one was.

"Then" is read from the activity log, which has the creation and the removal
of every link and outlives both, joined with the links that are there. The
links of today are evidence of today: a part written in a note of two tasks,
one of them unlinked since, would go to the task that is left.

Left nobody's, readable as parts and no task's handoff:

- a part in a note then linked to several tasks, whose writer held none or
  more than one of them, or was no worker;
- the same where one of those tasks has been purged: its leases went with it,
  so that the writer held only another cannot be known;
- a part in a note then linked to no task, though it is linked to one now;
- a part with no creation row: the first part of a note created with its
  text, and what was written before the log named parts.

What it cannot see: a link made before links were logged and gone since.

There is nothing to undo: the added rows cannot be deleted, the code before
this revision reads no ``attribute`` row, and an upgrade after a downgrade
adds none twice.

Revision ID: 0110
Revises: 0109
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0110"
down_revision: str | None = "0109"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Its own name so a test runs it against real rows. The two texts are the
# last heading of a handoff in the languages of the catalogue as of this
# revision: enough to leave the other parts out, since a part this adds a row
# for and that is no handoff is still not read as one.
BACKFILL = """
WITH written AS (
    SELECT p.id AS part_id, p.org_id, a.worker_id, a.ts,
           (a.diff->>'note_id')::uuid AS note_id
    FROM note_part p
    JOIN activity_log a
      ON a.org_id = p.org_id AND a.entity = 'note_part' AND a.entity_id = p.id
     AND a.action = 'create'
    WHERE (strpos(lower(p.body), 'outside the hub') > 0
           OR strpos(replace(lower(p.body), chr(8217), ''''), 'fuori dall''hub') > 0)
      AND NOT EXISTS (
          SELECT 1 FROM activity_log n
          WHERE n.org_id = p.org_id AND n.entity = 'note_part' AND n.entity_id = p.id
            AND n.action IN ('create', 'attribute') AND n.diff->>'task_id' IS NOT NULL
      )
),
links AS (
    SELECT org_id, entity_id AS link_id, (diff->>'note_id')::uuid AS note_id,
           (diff->>'task_id')::uuid AS task_id, ts AS since
    FROM activity_log
    WHERE entity = 'note_task_link' AND action = 'create' AND diff->>'kind' = 'artifact'
    UNION
    SELECT org_id, id, note_id, task_id, created_at
    FROM note_task_link
    WHERE kind = 'artifact'
),
linked AS (
    SELECT DISTINCT w.part_id, w.org_id, w.worker_id, w.ts, l.task_id
    FROM written w
    JOIN links l ON l.org_id = w.org_id AND l.note_id = w.note_id AND l.since <= w.ts
    WHERE NOT EXISTS (
        SELECT 1 FROM activity_log d
        WHERE d.org_id = w.org_id AND d.entity = 'note_task_link' AND d.entity_id = l.link_id
          AND d.action = 'delete' AND d.ts <= w.ts
    )
),
weighed AS (
    SELECT k.part_id, k.org_id, k.task_id,
           count(*) OVER part AS tasks,
           count(t.id) OVER part AS still_there,
           count(*) FILTER (WHERE h.held) OVER part AS held_tasks,
           h.held
    FROM linked k
    LEFT JOIN tasks t ON t.id = k.task_id
    CROSS JOIN LATERAL (
        SELECT EXISTS (
            SELECT 1 FROM task_leases s
            WHERE s.task_id = k.task_id AND s.holder_worker_id = k.worker_id
              AND s.acquired_at <= k.ts AND (s.released_at IS NULL OR s.released_at >= k.ts)
        ) AS held
    ) h
    WINDOW part AS (PARTITION BY k.part_id)
)
INSERT INTO activity_log (org_id, actor_kind, entity, entity_id, action, diff)
SELECT org_id, 'system', 'note_part', part_id, 'attribute',
       jsonb_build_object('task_id', task_id::text)
FROM weighed
WHERE tasks = 1 OR (still_there = tasks AND held_tasks = 1 AND held)
"""


def upgrade() -> None:
    op.execute(BACKFILL)


def downgrade() -> None:
    """Nothing to undo: see the module docstring."""
