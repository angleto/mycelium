"""The one place a note part is inserted, with the activity row that says so
(task 210eddd0, docs/adr/0125).

The row is what a part's author, its instant and its task are read from
afterwards (``work_handoff``, ``note_touch``, ``attribution``): a part without
one is nobody's, and nothing can say later what the note was linked to when
it was written. It used to be each caller's to write, and the writers of a
note's first part did not, so a handoff typed as a note's text was no task's.
A test searches the source for an insert made anywhere else.
"""

from __future__ import annotations

import uuid
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.models.note_link import NoteTaskLink
from mycelium_core.models.note_part import NotePart
from mycelium_core.services import audit


class PartInsert(StrEnum):
    """How a part comes to be in its note; the action of its activity row."""

    #: New: the row names the task it is written for.
    create = "create"
    #: Back under the id it had, from the bin or from a revision. The row of
    #: its creation still says whose it is, so this one names no task: the
    #: note's links of now would be a second and later answer.
    restore = "restore"


async def _only_task_of(session: AsyncSession, *, note_id: uuid.UUID) -> uuid.UUID | None:
    """The task the note is linked to as ``artifact``, when there is exactly
    one; a task in the bin counts, being a link like any other."""
    linked = (
        (
            await session.execute(
                select(NoteTaskLink.task_id)
                .where(NoteTaskLink.note_id == note_id, NoteTaskLink.kind == "artifact")
                .limit(2)
            )
        )
        .scalars()
        .all()
    )
    return linked[0] if len(linked) == 1 else None


async def insert_part(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    note_id: uuid.UUID,
    ord: int,
    body: str,
    title: str | None = None,
    lang: str | None = None,
    created_by: uuid.UUID | None = None,
    for_task_id: uuid.UUID | None = None,
    restored: tuple[uuid.UUID, int] | None = None,
    merged_from_note_id: uuid.UUID | None = None,
) -> NotePart:
    """Insert the part and write its activity row.

    A new part's row names ``for_task_id`` when the caller knows the task,
    otherwise the one task the note is linked to as ``artifact`` at this
    moment, and none when there are none or several. A caller that links the
    note in the same transaction links it first.

    ``restored`` is the id and the version of a part that is put back."""
    part = NotePart(
        org_id=org_id,
        note_id=note_id,
        ord=ord,
        title=title,
        body=body,
        lang=lang,
        created_by=created_by,
        merged_from_note_id=merged_from_note_id,
    )
    how = PartInsert.create
    if restored is not None:
        how = PartInsert.restore
        part.id, part.version = restored
    session.add(part)
    await session.flush()
    diff = {"note_id": str(note_id), "ord": str(ord)}
    if how is PartInsert.create:
        task_id = for_task_id or await _only_task_of(session, note_id=note_id)
        if task_id is not None:
            diff["task_id"] = str(task_id)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="note_part",
        entity_id=part.id,
        action=how.value,
        diff=diff,
    )
    return part


__all__ = ["PartInsert", "insert_part"]
