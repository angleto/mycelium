"""What a set of workers wrote: the tasks and the notes (docs/adr/0115).

Every revision and every activity row is stamped by the database with the
worker of the call that wrote it (migration 0079), so "what did these
sessions touch" is a read of those two tables by ``worker_id`` rather than a
reconstruction from the credential, which every session shares.

Read from both because neither covers the other. A revision is written for
an edit of a task's or a note's content and for a comment, not for a
comment's resolution, a note part's own lifecycle or a task created without
a body; the activity log has those, and keys a note part and a comment by
their own id, which is resolved here to the task or note they belong to.

What it does not read: the possession and work records that carry a worker
of their own (``task_moves``, ``task_leases``, ``task_verifications``,
``task_escalations``, ``time_entries``), which their readers already have;
the activity entries of a task's or a note's satellites keyed by their own
id (checklist items, relations, links), which are not resolved to their
owner; and memory blobs, which are neither a task nor a note. What was
written before migration 0079 names no worker and is not found.

Workspace isolation is the row-level policy of both tables: the session's
workspace is the only one read.
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class WrittenKind(enum.StrEnum):
    task = "task"
    note = "note"


@dataclass(frozen=True, slots=True)
class Written:
    """One task or note a worker wrote, and when it last did."""

    worker_id: uuid.UUID
    kind: WrittenKind
    entity_id: uuid.UUID
    last_at: dt.datetime


# One statement, so the two sources are read in one snapshot. Each branch is
# a range read of the partial index on ``(worker_id, <time>)`` that migration
# 0079 builds; the joins that resolve a note part or a comment to its owner
# run only on the rows the index returned. The kinds are literals here, so
# nothing the caller passes reaches the statement as syntax.
_WRITES = text(
    """
    WITH touched AS (
        SELECT r.worker_id,
               CASE r.entity_kind
                   WHEN 'task' THEN 'task'
                   WHEN 'note' THEN 'note'
                   WHEN 'annotation' THEN CASE WHEN c.task_id IS NOT NULL THEN 'task'
                                               WHEN p.note_id IS NOT NULL THEN 'note' END
               END AS kind,
               CASE r.entity_kind
                   WHEN 'annotation' THEN coalesce(c.task_id, p.note_id)
                   ELSE r.entity_id
               END AS entity_id,
               r.last_edit_at AS at
          FROM entity_revision r
          LEFT JOIN comments c ON r.entity_kind = 'annotation' AND c.id = r.entity_id
          LEFT JOIN note_part p ON p.id = c.note_part_id
         WHERE r.worker_id = ANY(:workers) AND r.last_edit_at > :since
        UNION ALL
        SELECT a.worker_id,
               CASE a.entity
                   WHEN 'task' THEN 'task'
                   WHEN 'note' THEN 'note'
                   WHEN 'note_part' THEN 'note'
                   WHEN 'annotation' THEN CASE WHEN c.task_id IS NOT NULL THEN 'task'
                                               WHEN cp.note_id IS NOT NULL THEN 'note' END
               END,
               CASE a.entity
                   WHEN 'note_part' THEN p.note_id
                   WHEN 'annotation' THEN coalesce(c.task_id, cp.note_id)
                   ELSE a.entity_id
               END,
               a.ts
          FROM activity_log a
          LEFT JOIN note_part p ON a.entity = 'note_part' AND p.id = a.entity_id
          LEFT JOIN comments c ON a.entity = 'annotation' AND c.id = a.entity_id
          LEFT JOIN note_part cp ON cp.id = c.note_part_id
         WHERE a.worker_id = ANY(:workers) AND a.ts > :since
           AND a.entity IN ('task', 'note', 'note_part', 'annotation')
    )
    SELECT worker_id, kind, entity_id, max(at) AS last_at
      FROM touched
     WHERE kind IS NOT NULL AND entity_id IS NOT NULL
     GROUP BY worker_id, kind, entity_id
     ORDER BY max(at) DESC
    """
)


async def writes_by_workers(
    session: AsyncSession,
    worker_ids: Sequence[uuid.UUID],
    since: dt.datetime,
) -> list[Written]:
    """The tasks and notes ``worker_ids`` wrote after ``since``, one entry per
    worker and object with the last time that worker wrote it, newest first.

    A comment counts for the task or note it is on, a note part for its
    note. An object deleted since is still returned: that it was written is
    what this answers."""
    if not worker_ids:
        return []
    rows = await session.execute(_WRITES, {"workers": list(worker_ids), "since": since})
    return [
        Written(
            worker_id=row.worker_id,
            kind=WrittenKind(row.kind),
            entity_id=row.entity_id,
            last_at=row.last_at,
        )
        for row in rows
    ]


__all__ = ["Written", "WrittenKind", "writes_by_workers"]
