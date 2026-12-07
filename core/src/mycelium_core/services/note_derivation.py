"""The record of what a model wrote from which notes (docs/adr/0106).

Every path that has a model write a note from other notes calls two things
from here, in this order:

- :func:`hold_sources` before it reads a source's text. It takes a KEY SHARE
  lock on the source rows, which conflicts with the erasure's FOR UPDATE and
  with nothing an ordinary edit takes. So a generation and an erasure of one
  of its sources are serialized: either the erasure waits for the generation
  to commit and then finds the derived note, or the generation waits for the
  erasure and reads what is left. Without it, an erasure that removes parts
  merged into a note (which survives) could commit while a generation over
  that note was still holding the removed text in memory.
- :func:`record` in the transaction that creates the derived note.

The database holds the second for every session: a note carrying
``origin_model_id`` with no row here is refused at commit (migration 0065).
Nothing holds the first: a new generator that reads before it holds is
exposed to the race above, and only its own test can say so.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.note import Note
from mycelium_core.models.note_derivation import NoteDerivation


async def hold_sources(session: AsyncSession, *, note_ids: Iterable[uuid.UUID]) -> None:
    """Lock the sources a generation is about to read, until its commit.

    A source erased while the lock was awaited is absent once it is granted
    (the row is gone when the erasure commits): the generation is refused as
    for a note that does not exist, rather than going on with what it read
    of it before."""
    ids = sorted(set(note_ids), key=str)
    if not ids:
        return
    held = set(
        (
            await session.execute(
                select(Note.id)
                .where(Note.id.in_(ids))
                .order_by(Note.id)
                .with_for_update(key_share=True)
            )
        )
        .scalars()
        .all()
    )
    if held != set(ids):
        raise NotFoundError(MessageCode.NOTE_NOT_FOUND)


async def record(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    derived_note_id: uuid.UUID,
    source_note_ids: Iterable[uuid.UUID],
) -> None:
    """Record that a model wrote ``derived_note_id`` from these notes."""
    for source_id in sorted(set(source_note_ids), key=str):
        session.add(
            NoteDerivation(org_id=org_id, source_note_id=source_id, derived_note_id=derived_note_id)
        )
    await session.flush()


async def derived_from(
    session: AsyncSession, *, source_note_ids: Iterable[uuid.UUID]
) -> set[uuid.UUID]:
    """The notes a model wrote directly from any of these notes."""
    ids = list(set(source_note_ids))
    if not ids:
        return set()
    return set(
        (
            await session.execute(
                select(NoteDerivation.derived_note_id).where(NoteDerivation.source_note_id.in_(ids))
            )
        )
        .scalars()
        .all()
    )
