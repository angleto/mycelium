"""Empty the workspace recycle bin.

Hard-deletes every soft-deleted task and note for the current
workspace (and their attachment blobs in the object store, if any),
plus every trashed note PART -- those live in their own side table
(migration 0089) and belong to notes that are usually still alive, so
no note purge would ever reach them.
Restricted to ``Role.admin`` (so owners and admins, never members).

:func:`purge_rows` is the permanent delete itself, and every path that
deletes tasks or notes for good on a person's word goes through it: this
one, the purge of a project or a client (``taxonomy``), a declined proposal
(``garden_review``) and the erasure of a note (``note_erasure``).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import delete, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.attachment_store import get_attachment_store
from mycelium_core.config import get_settings
from mycelium_core.db import index_maintenance_scope
from mycelium_core.models.attachment import Attachment
from mycelium_core.models.membership import Role
from mycelium_core.models.note import Note
from mycelium_core.models.note_part import NotePart, NotePartTrash
from mycelium_core.models.task import Task
from mycelium_core.services import audit, comment_search, note_title_search, row_locks
from mycelium_core.services.memory import erase_blobs_for_sources
from mycelium_core.services.rbac import require_role


async def empty_trash(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> dict[str, int]:
    """Permanently delete every soft-deleted task/note in the workspace,
    plus every trashed note part.

    Returns ``{"tasks": n, "notes": m, "note_parts": p}`` with the counts
    purged.
    """
    await require_role(session, org_id, actor_id, Role.admin)

    async def in_the_bin() -> row_locks.Rows:
        tasks = select(Task.id).where(Task.org_id == org_id, Task.deleted_at.is_not(None))
        notes = select(Note.id).where(Note.org_id == org_id, Note.deleted_at.is_not(None))
        return row_locks.Rows(
            frozenset((await session.execute(tasks)).scalars()),
            frozenset((await session.execute(notes)).scalars()),
        )

    # Read again once held: one restored while this waited stays.
    held = await row_locks.hold_all(session, in_the_bin)
    task_ids, note_ids = list(held.task_ids), list(held.note_ids)
    blobs_deleted = await purge_rows(session, task_ids=task_ids, note_ids=note_ids)
    # Trashed note PARTS are in the bin too (migration 0089), so emptying
    # the bin empties them -- including those belonging to notes that are
    # very much alive. Entries whose note was purged above are already
    # gone with it (FK note_id ON DELETE CASCADE); this DELETE catches the
    # rest. No blob sweep: a part's search blob is dropped when it is
    # trashed, not when it is purged.
    trashed_part_ids = list(
        (await session.execute(select(NotePartTrash.id).where(NotePartTrash.org_id == org_id)))
        .scalars()
        .all()
    )
    if trashed_part_ids:
        await session.execute(delete(NotePartTrash).where(NotePartTrash.id.in_(trashed_part_ids)))
    parts_purged = len(trashed_part_ids)
    await session.flush()

    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="workspace",
        entity_id=org_id,
        action="empty_trash",
        diff={
            "tasks": len(task_ids),
            "notes": len(note_ids),
            "note_parts": parts_purged,
            "blobs": blobs_deleted,
        },
    )
    return {"tasks": len(task_ids), "notes": len(note_ids), "note_parts": parts_purged}


# What names a task or a note by its id with no foreign key, so no cascade
# reaches it: the title a webhook delivery carries, sent or pending, and what
# the classifier read or was asked to read. The job goes before what was read
# for it: a batch that holds the job is waited for there, and what it wrote is
# then seen (``garden_classify.process_classification_jobs``).
_ROWS_NAMING = (
    "DELETE FROM webhook_deliveries WHERE entity = :kind AND entity_id = ANY(CAST(:ids AS uuid[]))",
    "DELETE FROM classification_jobs"
    " WHERE node_kind = :kind AND node_id = ANY(CAST(:ids AS uuid[]))",
    "DELETE FROM precomputed_suggestions"
    " WHERE node_kind = :kind AND node_id = ANY(CAST(:ids AS uuid[]))",
)


async def erase_rows_naming(
    session: AsyncSession, *, task_ids: Sequence[uuid.UUID], note_ids: Sequence[uuid.UUID]
) -> None:
    """Delete the rows that hold words of these tasks and notes and that no
    foreign key ties to them. For every hard delete, the timer's too."""
    for kind, ids in (("task", task_ids), ("note", note_ids)):
        if ids:
            for stmt in _ROWS_NAMING:
                await session.execute(text(stmt), {"kind": kind, "ids": [str(i) for i in ids]})


async def purge_rows(
    session: AsyncSession,
    *,
    task_ids: list[uuid.UUID],
    note_ids: list[uuid.UUID],
) -> int:
    """Hard-delete these tasks and notes with everything that hangs off them,
    and return how many search blobs went with them. The one implementation
    of a permanent delete (module docstring). The caller has already decided,
    and checked who may decide, that these rows go.

    Off-DB attachment bytes go first, then the search blobs by provenance and
    the rows that name these by id alone (:func:`erase_rows_naming`), then the
    row DELETEs whose FK CASCADEs clear the satellites.

    What it leaves, measured by looking for a marker in every column
    (``core/tests/test_project_purge_leaves.py``): the activity log, and the
    facts extracted from a note, whose foreign key only forgets the note.

    The rows are locked first, before their blobs are erased: the note before
    its blobs is the order of a move, which re-scopes the blobs of a note it
    holds (the inbound router's move too), and the erasure of one note
    deadlocked with the router when it took the blobs first
    (``note_erasure.gdpr_erase_note``)."""
    rows = row_locks.Rows(frozenset(task_ids), frozenset(note_ids))

    async def these() -> row_locks.Rows:
        return rows

    await row_locks.hold_all(session, these)
    if task_ids or note_ids:
        # S3-backed attachments need the bucket cleanup before the row
        # CASCADE drops their metadata (otherwise we orphan objects).
        conds = []
        if task_ids:
            conds.append(Attachment.task_id.in_(task_ids))
        if note_ids:
            conds.append(Attachment.note_id.in_(note_ids))
        stored = await session.execute(
            select(Attachment.storage_key).where(or_(*conds), Attachment.storage_key.is_not(None))
        )
        keys = [k for k in stored.scalars().all() if k is not None]
        if keys:
            store = get_attachment_store(get_settings())
            for key in keys:
                await store.delete(key)

    # Erase the search blobs by provenance BEFORE the row DELETEs (task
    # c5da112c): the bulk Core DELETE below bypasses the ORM mapper
    # listeners that normally clean the index blobs, and the note_part
    # rows (whose ids the provenance carries) die in the row CASCADE --
    # collecting them afterwards would be too late. Without this, a
    # purged note/task leaves orphaned, still-retrievable blobs.
    # Whole-entity pairs are included ON PURPOSE: a permanent delete is a
    # SOVEREIGN human act, so it mirrors ``gdpr_erase`` -- a derived memory
    # whose only provenance was a purged row dies with it. The autonomous
    # retention sweep deliberately does NOT do this (see
    # ``entity_revisions.hard_delete_soft_deleted``).
    sources: list[tuple[str, str]] = [("task", str(tid)) for tid in task_ids]
    sources.extend(("note", str(nid)) for nid in note_ids)
    sources.extend(note_title_search.sources_of_notes(note_ids))
    # The comments of the purged tasks and parts die in the same cascade
    # (docs/adr/0120).
    sources.extend(await comment_search.sources_of_tasks(session, list(task_ids)))
    if note_ids:
        part_ids = (
            (await session.execute(select(NotePart.id).where(NotePart.note_id.in_(note_ids))))
            .scalars()
            .all()
        )
        sources.extend(("note_part", str(pid)) for pid in part_ids)
        sources.extend(await comment_search.sources_of_parts(session, list(part_ids)))
    # Outside the request's project perimeter: a task's blob has no project and
    # a note's has its note's, so under a request that names another one the
    # provenance would go and the blob, with the text, would stay.
    async with index_maintenance_scope(session):
        blobs_deleted = await erase_blobs_for_sources(session, sources=sources)
    await erase_rows_naming(session, task_ids=task_ids, note_ids=note_ids)

    if task_ids:
        await session.execute(delete(Task).where(Task.id.in_(task_ids)))
    if note_ids:
        await session.execute(delete(Note).where(Note.id.in_(note_ids)))
    return blobs_deleted
