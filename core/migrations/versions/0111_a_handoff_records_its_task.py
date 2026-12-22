"""A handoff records its task (task 210eddd0, docs/adr/0125).

Whose handoff a part is stands in an activity row of the part, action
``handoff``, appended when its text became one (``note_part_rows``), and
``work_handoff`` reads it from there and from nowhere else. The parts already
there have none, so this appends one, as the system's, for each part in the
form of a handoff whose task the records of its writing establish, in its note
or in the bin. The rule is the service's, the task the note was linked to as
``artifact`` when the text became a handoff, asked of what the log can date:

- a part not written again since its insert became one at the insert: the one
  task the note was then linked to, or, when it was linked to several and all
  are still there, the one whose lease the inserting worker held then, if it
  held exactly one;
- a part written again since became one at some write the log does not tell
  apart from the others: the task the note was linked to alone at every moment
  from the insert to the last write, when there is one.

The links are read from the log, which has the creation and the removal of
each and outlives both, joined with the links that are there: those of today
are evidence of today. The purge of a task takes its links without logging it,
and shows all the same: a task that went to the bin and never came back, and
the bin emptied after that, was gone from that instant.

The insert is dated by the part's ``create`` row. A first part, saved with the
note's text, has none, and is dated by the note's row of the same transaction.
The last write is ``updated_at``, which a reorder or a merge moves too, and for
a part in the bin the instant it went there. "Not written again" is that
instant not after the insert, or the part's first version with no later write
of the note as a whole, which is the one edit that leaves the version as it
is. The new row names the row that dated the insert in ``of``, so the worker
and the round of an old handoff are still those of its insert, as they were
read before.

Left nobody's, readable as parts, no task's handoff, and told as such to
whoever reads the task (``work_handoff.of_no_task``):

- a part never written again, in a note then linked to no task, or to several
  whose writer held none or more than one of them, or of which one was purged
  since, its leases with it;
- a part written again while the note was linked to a second task, or to
  none, for any part of the time between;
- a part of a note put back to one of its revisions since: the text may be
  any of them;
- a part in a note then of one task, where another once linked had been purged
  before in a way the log does not date for the task: with its project or its
  client, or by the retention of the bin;
- a part no row dates: a first part put back by a restore, and what was
  written before the log.

A handoff that is only in a revision of its note is not looked at; put back
from there, it is nobody's. A link made before links were logged and gone since
is not seen.

There is nothing to undo: the rows cannot be deleted, the code before this
revision reads none, and an upgrade after a downgrade adds none twice.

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
# for and that is no handoff is still not read as one, and one that becomes a
# handoff later gets a row that comes after this.
BACKFILL = """
WITH parts AS (
    SELECT id, org_id, body, version, note_id, created_at, updated_at AS last_write,
           coalesce(merged_from_note_id, note_id) AS born_in
    FROM note_part
    UNION ALL
    -- The bin does not keep when a part was inserted.
    SELECT id, org_id, body, part_version, note_id, NULL, trashed_at,
           coalesce(merged_from_note_id, note_id)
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
            AND n.action = 'handoff'
      )
),
dated AS (
    SELECT p.id AS part_id, a.id AS row_id, a.worker_id, a.ts,
           (a.diff->>'note_id')::uuid AS note_id
    FROM old p
    JOIN activity_log a
      ON a.org_id = p.org_id AND a.entity = 'note_part' AND a.entity_id = p.id
     AND a.action = 'create'
    UNION ALL
    SELECT p.id, a.id, a.worker_id, a.ts, a.entity_id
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
written AS (
    SELECT DISTINCT ON (p.id)
           p.id AS part_id, p.org_id, p.note_id AS stands_in, p.last_write,
           d.row_id, d.worker_id, d.ts, d.note_id,
           p.last_write > d.ts AND (p.version > 1 OR EXISTS (
               SELECT 1 FROM activity_log e
               WHERE e.org_id = p.org_id AND e.entity = 'note'
                 AND e.entity_id IN (d.note_id, p.note_id) AND e.ts > d.ts
                 AND e.action IN ('update', 'append', 'transcribe')
           )) AS again
    FROM old p
    JOIN dated d ON d.part_id = p.id
    WHERE NOT EXISTS (
        SELECT 1 FROM activity_log r
        WHERE r.org_id = p.org_id AND r.entity = 'note' AND r.action = 'restore_revision'
          AND r.entity_id IN (d.note_id, p.note_id) AND r.ts >= d.ts
    )
    ORDER BY p.id, d.ts, d.row_id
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
spans AS (
    SELECT l.org_id, l.note_id, l.task_id, l.since,
           coalesce(least(removed.ts, purged.ts), 'infinity') AS until
    FROM links l
    CROSS JOIN LATERAL (
        SELECT min(d.ts) AS ts FROM activity_log d
        WHERE d.org_id = l.org_id AND d.entity = 'note_task_link' AND d.entity_id = l.link_id
          AND d.action = 'delete'
    ) removed
    CROSS JOIN LATERAL (
        SELECT min(e.ts) AS ts
        FROM activity_log b
        JOIN activity_log e
          ON e.org_id = b.org_id AND e.entity = 'workspace' AND e.action = 'empty_trash'
         AND e.ts > b.ts
        WHERE b.org_id = l.org_id AND b.entity = 'task' AND b.entity_id = l.task_id
          AND b.action = 'soft_delete'
          AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id = l.task_id)
          AND NOT EXISTS (
              SELECT 1 FROM activity_log r
              WHERE r.org_id = b.org_id AND r.entity = 'task' AND r.entity_id = b.entity_id
                AND r.action = 'restore' AND r.ts > b.ts
          )
    ) purged
    WHERE l.note_id IN (SELECT note_id FROM written UNION SELECT stands_in FROM written)
),
linked AS (
    SELECT w.part_id, w.org_id, w.worker_id, w.ts, w.last_write, w.row_id, w.again,
           w.note_id, w.stands_in, s.task_id, max(s.until) AS until
    FROM written w
    JOIN spans s
      ON s.org_id = w.org_id AND s.note_id = w.note_id AND s.since <= w.ts AND s.until > w.ts
    GROUP BY w.part_id, w.org_id, w.worker_id, w.ts, w.last_write, w.row_id, w.again,
             w.note_id, w.stands_in, s.task_id
),
weighed AS (
    SELECT k.*,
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
SELECT w.org_id, 'system', 'note_part', w.part_id, 'handoff',
       jsonb_build_object('task_id', w.task_id::text, 'n', 1, 'at', w.ts, 'of', w.row_id::text)
FROM weighed w
WHERE CASE WHEN w.again
    THEN w.tasks = 1 AND w.until > w.last_write AND NOT EXISTS (
        SELECT 1 FROM spans o
        WHERE o.org_id = w.org_id AND o.note_id IN (w.note_id, w.stands_in)
          AND o.task_id <> w.task_id AND o.since <= w.last_write AND o.until > w.ts
    )
    ELSE w.tasks = 1 OR (w.still_there = w.tasks AND w.held_tasks = 1 AND w.held)
END
"""


def upgrade() -> None:
    op.execute(BACKFILL)


def downgrade() -> None:
    """Nothing to undo: see the module docstring."""
