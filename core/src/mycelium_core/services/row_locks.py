"""How a transaction takes a whole set of tasks and notes (docs/adr/0133).

A purge, the emptying of the bin and a project that changes client need every
row of a set. Taken one after the other they would be held while the next is
awaited, and whoever holds two of them the other way round deadlocks: an
agent's turn writes tasks and notes in whatever order it reads them, so no
order kept here is everyone's. So nothing of the set is held while waiting:
all of it is taken at once, or none, and one busy row is waited for with empty
hands before trying again.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import NamedTuple

from sqlalchemy import BindParameter, Select, and_, any_, literal, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.models.note import Note
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.task import Task
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.services import note_lineage

# Rounds before the set is awaited row by row, tasks first and the notes in
# the order of ``note_lineage``: a project written without pause would
# otherwise never be found free.
_ROUNDS = 50


class Rows(NamedTuple):
    task_ids: frozenset[uuid.UUID]
    note_ids: frozenset[uuid.UUID]


async def hold_all(
    session: AsyncSession, read: Callable[[], Awaitable[Rows]], *, retag: bool = False
) -> Rows:
    """Lock what ``read`` answers until the commit, and return it.

    ``read`` is asked again once the rows are held, so a row that left the set
    while this waited is not in the answer, and one that joined it is.

    FOR UPDATE, for a delete. ``retag`` takes what a change of tags needs: the
    notes FOR NO KEY UPDATE, which an index write of a title excludes and a
    part being written does not, and the tasks FOR KEY SHARE, which only a
    delete excludes."""
    for _ in range(_ROUNDS):
        point = await session.begin_nested()
        rows = await read()
        busy = await _take(session, rows, retag=retag)
        if busy is None:
            again = await read()
            if again.task_ids <= rows.task_ids and again.note_ids <= rows.note_ids:
                await point.commit()
                return again
        await point.rollback()
        if busy is not None:
            point = await session.begin_nested()
            await session.execute(_locking(*busy, retag=retag))
            await point.rollback()
    rows = await read()
    await session.execute(_locking(Task, rows.task_ids, retag=retag))
    await note_lineage.hold_in_order(session, rows.note_ids, key_share=retag)
    again = await read()
    return Rows(again.task_ids & rows.task_ids, again.note_ids & rows.note_ids)


async def rows_of_projects(session: AsyncSession, project_ids: Sequence[uuid.UUID]) -> Rows:
    """The tasks and notes these projects hold now."""
    tasks = await session.execute(select(TaskTag.task_id).where(TaskTag.tag_id.in_(project_ids)))
    notes = await session.execute(select(NoteTag.note_id).where(NoteTag.tag_id.in_(project_ids)))
    return Rows(frozenset(tasks.scalars()), frozenset(notes.scalars()))


async def _take(
    session: AsyncSession, rows: Rows, *, retag: bool
) -> tuple[type[Task] | type[Note], list[uuid.UUID]] | None:
    """Lock what is free. Answers a row somebody else holds, or None when
    all that still exist are held."""
    for model, ids in ((Task, rows.task_ids), (Note, rows.note_ids)):
        if not ids:
            continue
        taken = await session.execute(_locking(model, ids, retag=retag, skip_locked=True))
        missing = ids - set(taken.scalars())
        if missing:
            there = select(model.id).where(model.id == any_(_array(missing))).limit(1)
            busy = (await session.execute(there)).scalar_one_or_none()
            if busy is not None:
                return model, [busy]
    return None


def _locking(
    model: type[Task] | type[Note],
    ids: Iterable[uuid.UUID],
    *,
    retag: bool,
    skip_locked: bool = False,
) -> Select[tuple[uuid.UUID]]:
    ours = select(model.id).where(model.id == any_(_array(ids))).order_by(model.id)
    if retag and model is Task:
        # With the row that says the task's project: a move deletes it, and
        # unlike a note's does not hold the task.
        return (
            ours.join(TaskTag, TaskTag.task_id == Task.id)
            .join(Tag, and_(Tag.id == TaskTag.tag_id, Tag.kind == TagKind.project))
            .with_for_update(of=(Task, TaskTag), read=True, key_share=True, skip_locked=skip_locked)
        )
    return ours.with_for_update(of=model, key_share=retag, skip_locked=skip_locked)


def _array(ids: Iterable[uuid.UUID]) -> BindParameter[list[uuid.UUID]]:
    return literal(sorted(ids, key=str), ARRAY(PG_UUID(as_uuid=True)))
