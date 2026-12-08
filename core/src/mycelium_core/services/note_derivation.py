"""The record of what a model wrote from which notes (docs/adr/0106).

Every path that has a model write something from the text of notes calls
two things from here:

- :func:`hold_sources` when it is about to write, with the text it read of
  each source. It takes a KEY SHARE lock on the source rows, which conflicts
  with the erasure's FOR UPDATE and with nothing an ordinary edit takes, and
  then checks that each source still exists and still reads as the text the
  generation read. So a generation and an erasure of one of its sources are
  serialized at the write: either the generation holds first, and the
  erasure waits for it to commit and then finds what it wrote; or the
  erasure holds first, and the generation, once it commits, finds the source
  gone (``NOTE_NOT_FOUND``) or its text changed (``CONFLICT_STALE_VERSION``)
  and writes nothing. The second case is the host's: an erasure that removes
  the parts merged into a note leaves the note, so only the comparison of
  the text tells the generation that what it read is no longer there.
- :func:`record` in the transaction that creates a derived note.

Held at the write, not before the read. A lock taken before the read lasts
through the model call, which takes seconds and can take minutes, and the
person's erasure waited for it: measured by the independent verification of
6e7f9c0e, where an erasure behind a knowledge-graph extraction in flight
did not return until the extraction did. The comparison at the write costs
one more read of the sources' text, and a generation whose source was
edited while the model was reading it is refused rather than written from
a text the note no longer has.

The database holds :func:`record` for every session: a note carrying
``origin_model_id`` with no row here is refused at commit (migration 0065).
Nothing holds :func:`hold_sources`: a new generator that writes without it is
exposed to the race above, and only its own test can say so.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import ConflictError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.note import Note
from mycelium_core.models.note_derivation import NoteDerivation
from mycelium_core.services import notes as notes_svc


async def hold_sources(session: AsyncSession, *, read: Mapping[uuid.UUID, str]) -> None:
    """Lock the notes a generation read, until its commit, and check that
    each still reads as ``read[note_id]``, the text the generation read of
    it. Called before the generation's first write.

    A source gone is refused as a note that does not exist; a source whose
    text changed since it was read is refused as a stale read: either way
    the generation writes nothing from what it read."""
    ids = sorted(set(read), key=str)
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
    for note_id in ids:
        if await notes_svc.get_body(session, note_id=note_id) != read[note_id]:
            raise ConflictError(MessageCode.CONFLICT_STALE_VERSION)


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
