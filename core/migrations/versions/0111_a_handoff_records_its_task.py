"""A handoff records the task it hands off (task 210eddd0, docs/adr/0125).

The task a part is written for is named by the activity row of its creation
(``diff.task_id``, ``note_part_rows.insert_part``), and ``work_handoff`` reads
whose handoff a part is from there and from nowhere else. A creation row
already written does not name it, and the log is append-only, so this adds
beside it a row of its own, action ``attribute``, for each part in the form of
a handoff whose task the records of its writing establish, in its note or in
the bin:

- the note was then linked as ``artifact`` to one task alone: that task;
- it was then linked to several, all of them still there: the one whose lease
  the worker that created the part held at that instant, when exactly one was.

"Then" is read from the activity log, which has the creation and the removal
of every link and outlives both, joined with the links that are there. The
links of today are evidence of today: a part written in a note of two tasks,
one of them unlinked since, would go to the task that is left.

The purge of a task takes its links without logging their removal. It shows in
the log all the same: a task that went to the bin and never came back, and the
bin emptied after that, was gone from that instant, and its link with it.

The first part of a note, saved with the note's text, had no creation row
before this version. The note's own row of that write is of the same
transaction, so it carries the instant the part was inserted at, and the
worker: the part is weighed from it like the others. It is found by that
instant and only among the writes that insert a first part.

The instant that counts is the insert's, for a part edited since as for any
other, though the text that is a handoff may have come with the edit. The
service does the same with a part added from this version on: whose it is
stands in the row of its creation, and no edit changes it. The instant of the
edit was weighed and refused: the log says that a part was edited, not which
edit gave it the form, so a comma corrected after a second task was linked
would take a handoff from the task it was written for, or give it to the
other. So a part inserted before its note had a task is nobody's, and told;
and one inserted for a task stays that task's, a text written in it for a
second task linked later included, which is the case this gets wrong.

Left nobody's, readable as parts and no task's handoff
(``work_handoff.of_no_task`` tells whoever reads the task that one stands
there):

- a part in a note then linked to several tasks, whose writer held none or
  more than one of them, or was no worker;
- the same where one of those tasks has been purged since: its leases went
  with it, so that the writer held only another cannot be known;
- a part in a note then of one task alone, where another task once linked
  there had been purged before in a way the log does not date for the task:
  with its project or its client, or by the retention of the bin. The note
  looks linked to both, and one of them is gone;
- a part in a note then linked to no task, though it is linked to one now;
- a part with no row of its own and none of its note at its instant: a first
  part put back by a restore, which dates it anew, and what was written
  before the log.

A handoff that is in no note and not in the bin, only in a revision of its
note, is not looked at: brought back from there, it is nobody's.

What it cannot see: a link made before links were logged and gone since.

There is nothing to undo: the added rows cannot be deleted, the code before
this revision reads no ``attribute`` row, and an upgrade after a downgrade
adds none twice.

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

# Its own name so a test runs it against real rows. The two texts are the
# last heading of a handoff in the languages of the catalogue as of this
# revision: enough to leave the other parts out, since a part this adds a row
# for and that is no handoff is still not read as one.
BACKFILL = """
WITH parts AS (
    SELECT id, org_id, body, created_at, coalesce(merged_from_note_id, note_id) AS born_in
    FROM note_part
    UNION ALL
    -- The bin does not keep when a part was inserted.
    SELECT id, org_id, body, NULL, coalesce(merged_from_note_id, note_id)
    FROM note_part_trash
),
old AS (
    SELECT p.*
    FROM parts p
    WHERE (strpos(lower(p.body), 'outside the hub') > 0
           OR strpos(replace(lower(p.body), chr(8217), ''''), 'fuori dall''hub') > 0)
      AND NOT EXISTS (
          SELECT 1 FROM activity_log n
          WHERE n.org_id = p.org_id AND n.entity = 'note_part' AND n.entity_id = p.id
            AND n.action IN ('create', 'attribute') AND n.diff->>'task_id' IS NOT NULL
      )
),
written AS (
    SELECT p.id AS part_id, p.org_id, a.worker_id, a.ts,
           (a.diff->>'note_id')::uuid AS note_id
    FROM old p
    JOIN activity_log a
      ON a.org_id = p.org_id AND a.entity = 'note_part' AND a.entity_id = p.id
     AND a.action = 'create'
    UNION
    SELECT p.id, p.org_id, a.worker_id, a.ts, a.entity_id
    FROM old p
    JOIN activity_log a
      ON a.org_id = p.org_id AND a.entity = 'note' AND a.entity_id = p.born_in
     AND a.ts = p.created_at
     AND a.action IN ('create', 'update', 'append', 'transcribe')
    WHERE NOT EXISTS (
        SELECT 1 FROM activity_log c
        WHERE c.org_id = p.org_id AND c.entity = 'note_part' AND c.entity_id = p.id
          AND c.action = 'create'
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
      AND NOT EXISTS (
        SELECT 1
        FROM activity_log b
        JOIN activity_log e
          ON e.org_id = b.org_id AND e.entity = 'workspace' AND e.action = 'empty_trash'
         AND e.ts > b.ts AND e.ts <= w.ts
        WHERE b.org_id = w.org_id AND b.entity = 'task' AND b.entity_id = l.task_id
          AND b.action = 'soft_delete'
          AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id = l.task_id)
          AND NOT EXISTS (
              SELECT 1 FROM activity_log r
              WHERE r.org_id = b.org_id AND r.entity = 'task' AND r.entity_id = b.entity_id
                AND r.action = 'restore' AND r.ts > b.ts
          )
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
