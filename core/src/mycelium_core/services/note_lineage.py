"""Where the text of a note came from, and the order in which notes are held
(docs/adr/0106).

Two questions, answered from the two records of a generation
(``note_derivation`` and ``generation_source``):

- :func:`lineage`: the notes and the email messages the *present* text of a
  note came from. A writer records it whole on what it writes, so the record
  outlives every note in between (a distillation purged, a host purged, a
  part moved on).
- :func:`ancestors`: every note a note's text came through, which is what
  orders the locks. An erasure locks the note it erases and then, round after
  round, the notes written from it; every one of those has the erased note
  among its ancestors. A writer holds the notes it read and all their
  ancestors, the ones with fewer ancestors first (:func:`hold_lineage`). So a
  writer that holds anything an erasure will want has already held, or is
  waiting for, the note that erasure locked first, and the two never wait for
  each other. It also means that no row a writer records can name a note an
  erasure is deleting.

The ancestors of a note are those it was written from, those it received
text from (``generation_source.host_note_id``, kept after the text moved on
or was deleted for good: a note that passed a part on is still downstream of
where the part came from), and their ancestors, to a fixpoint. The number of
a note's ancestors orders it: a note written from another has every ancestor
of that note and that note too, so strictly more.

Measured against the checker's attacks of 21 December 2026 (task ef7d062d):
ordered by the origins of the *live* parts only, a note that had passed its
parts on counted none, tied with the origin, and was held before it by id;
the erasure, holding the origin, then waited for it (``DeadlockDetectedError``
in two of the checker's runs). What this does not cover: two notes each of
which received text from the other (a part merged back where it came from)
are each other's ancestors; such a pair is ordered by id, and an erasure of
one racing a writer over both can still be aborted by PostgreSQL's deadlock
detection, which rolls one back whole.

This module reads models only, so the memory and the knowledge graph can
record a lineage without importing the note services.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence

from sqlalchemy import any_, func, literal, or_, select
from sqlalchemy import column as sql_column
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.email import EmailMessage
from mycelium_core.models.note import Note
from mycelium_core.models.note_derivation import GenerationSource, NoteDerivation
from mycelium_core.models.note_part import NotePart, NotePartTrash
from mycelium_core.models.note_title_index_pointer import NOTE_TITLE_SOURCE_KIND

#: The kinds of provenance that name a note's text: the note, one of its
#: parts, its title.
NOTE_SOURCE_KINDS = ("note", "note_part", NOTE_TITLE_SOURCE_KIND)


async def _holders(
    session: AsyncSession, part_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    """The note holding each of these parts, live or in its part bin."""
    found: dict[uuid.UUID, uuid.UUID] = {}
    if not part_ids:
        return found
    for model in (NotePart, NotePartTrash):
        for part_id, note_id in (
            await session.execute(select(model.id, model.note_id).where(model.id.in_(part_ids)))
        ).tuples():
            found[part_id] = note_id
    return found


async def carried(
    session: AsyncSession, note_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """For each of these notes, the notes its present text came from: those a
    model wrote it from, and those its parts, live or in its part bin, came
    from (moved there by a merge, or written there by a model). Every writer
    records the whole lineage and not its last step, so one level is all of
    it."""
    ids = list(set(note_ids))
    found: dict[uuid.UUID, set[uuid.UUID]] = {n: set() for n in ids}
    if not ids:
        return found
    derived = (
        await session.execute(
            select(NoteDerivation.derived_note_id, NoteDerivation.source_note_id).where(
                NoteDerivation.derived_note_id.in_(ids)
            )
        )
    ).tuples()
    pairs: list[tuple[uuid.UUID, uuid.UUID | None]] = list(derived)
    for model in (NotePart, NotePartTrash):
        for column in (GenerationSource.part_id, GenerationSource.moved_part_id):
            pairs.extend(
                (
                    await session.execute(
                        select(model.note_id, GenerationSource.source_note_id)
                        .join(GenerationSource, column == model.id)
                        .where(model.note_id.in_(ids), GenerationSource.source_note_id.is_not(None))
                    )
                ).tuples()
            )
    for note_id, source_id in pairs:
        if source_id is not None and source_id != note_id:
            found[note_id].add(source_id)
    return found


async def carried_messages(session: AsyncSession, note_ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
    """The email messages the present text of these notes came from."""
    ids = list(set(note_ids))
    if not ids:
        return set()
    parts = [
        *(await session.execute(select(NotePart.id).where(NotePart.note_id.in_(ids)))).scalars(),
        *(
            await session.execute(select(NotePartTrash.id).where(NotePartTrash.note_id.in_(ids)))
        ).scalars(),
    ]
    recorded = (
        await session.execute(
            select(GenerationSource.source_email_message_id).where(
                GenerationSource.source_email_message_id.is_not(None),
                or_(
                    GenerationSource.derived_note_id.in_(ids),
                    GenerationSource.part_id.in_(parts),
                    GenerationSource.moved_part_id.in_(parts),
                ),
            )
        )
    ).scalars()
    made_from = (
        await session.execute(select(EmailMessage.id).where(EmailMessage.linked_note_id.in_(ids)))
    ).scalars()
    return {m for m in [*recorded, *made_from] if m is not None}


async def lineage(
    session: AsyncSession, note_ids: Iterable[uuid.UUID]
) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """These notes with every note, and the email messages, their present text
    came from.

    Recorded whole, not one step at a time: a step is a row that goes when its
    note is deleted for good, and what was written from a note thrown away in
    between would no longer be found from the first one."""
    ids = set(note_ids)
    found = await carried(session, ids)
    everything = ids.union(*found.values()) if found else ids
    return everything, await carried_messages(session, ids)


async def ancestors(
    session: AsyncSession, note_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """For each of these notes and each of their ancestors, every note its
    text came through (module docstring), followed to a fixpoint."""
    direct: dict[uuid.UUID, set[uuid.UUID]] = {}
    frontier = set(note_ids)
    while frontier:
        ids = sorted(frontier, key=str)
        among = any_(literal(ids, ARRAY(PG_UUID(as_uuid=True))))
        for n in ids:
            direct[n] = set()
        rows = [
            *(
                await session.execute(
                    select(NoteDerivation.derived_note_id, NoteDerivation.source_note_id).where(
                        NoteDerivation.derived_note_id == among
                    )
                )
            ).tuples(),
            *(
                await session.execute(
                    select(GenerationSource.host_note_id, GenerationSource.source_note_id).where(
                        GenerationSource.host_note_id == among,
                        GenerationSource.source_note_id.is_not(None),
                    )
                )
            ).tuples(),
        ]
        for note_id, source_id in rows:
            if note_id is not None and source_id is not None and source_id != note_id:
                direct[note_id].add(source_id)
        frontier = {s for sources in direct.values() for s in sources} - direct.keys()
    closed: dict[uuid.UUID, set[uuid.UUID]] = {}
    for n in direct:
        seen: set[uuid.UUID] = set()
        stack = list(direct[n])
        while stack:
            a = stack.pop()
            if a in seen or a == n:
                continue
            seen.add(a)
            stack.extend(direct.get(a, ()))
        closed[n] = seen
    return closed


async def in_lock_order(session: AsyncSession, note_ids: Iterable[uuid.UUID]) -> list[uuid.UUID]:
    """These notes in the order every writer holds them: fewer ancestors
    first, then by id (module docstring). A transaction that locks several
    notes outright (the purge of the bin) takes them in this order too, so it
    never holds a later one while a writer that holds an earlier one waits
    for it."""
    ids = set(note_ids)
    found = await ancestors(session, ids)
    return sorted(ids, key=lambda n: (len(found.get(n, ())), str(n)))


async def hold_in_order(
    session: AsyncSession, note_ids: Iterable[uuid.UUID], *, key_share: bool = False
) -> None:
    """Lock these notes outright until the commit, in the order every writer
    holds them (:func:`in_lock_order`): what a transaction does before it
    deletes several notes, or re-tags them. One statement, because a project
    can hold thousands: PostgreSQL locks the rows of an ordered SELECT in its
    order.

    FOR UPDATE; ``key_share`` takes FOR NO KEY UPDATE instead, which lets a
    part being written go on, since its writer holds the note's key
    (:func:`hold_note`)."""
    order = await in_lock_order(session, note_ids)
    if not order:
        return
    ranked = (
        func.unnest(literal(order, ARRAY(PG_UUID(as_uuid=True))))
        .table_valued(sql_column("id", PG_UUID(as_uuid=True)), with_ordinality="rank", name="held")
        .render_derived()
    )
    await session.execute(
        select(Note.id)
        .join(ranked, ranked.c.id == Note.id)
        .order_by(ranked.c.rank)
        .with_for_update(of=Note, key_share=key_share)
    )


async def hold_note(session: AsyncSession, note_id: uuid.UUID) -> None:
    """Hold one note FOR KEY SHARE until the commit. An act on what a note
    contains does this before it writes: a change to a part, a comment on one,
    a file, a checklist item.

    None of those writes the note's own row, and a change to a part or a
    comment locks the part alone. An erasure locks the note, reads what was
    done to it (``note_erasure._untouched``) and deletes it, so without this
    it read past an act that was still open, waited for it at the delete, and
    took a text the person had been told was saved (task ffd568dd). Held, the
    note orders the two: the erasure finds the act, or the act finds no note.
    A new row takes the same lock by its foreign key, and is refused there
    with the database's words instead of "not found".

    KEY SHARE conflicts with that lock and with a delete, and with no edit of
    the note or of what it contains: two people writing two parts of one note
    do not wait for each other. It is the first thing an act locks, so an act
    that waits for the note keeps nobody waiting, and no trash, merge or
    generation can wait for it in a circle. The ancestors are not held,
    because an act on one note takes nothing from another. A transaction that
    acts on two notes, in the opposite order of an erasure, can still meet the
    database's deadlock detection, which refuses one of the two whole.

    Refused as absent when the note is gone."""
    held = select(Note.id).where(Note.id == note_id).with_for_update(read=True, key_share=True)
    if (await session.execute(held)).scalar_one_or_none() is None:
        raise NotFoundError(MessageCode.NOTE_NOT_FOUND)


async def hold_lineage(
    session: AsyncSession,
    note_ids: Iterable[uuid.UUID],
    *,
    exclusive: Iterable[uuid.UUID] = (),
    require: bool = True,
) -> None:
    """Hold these notes and every ancestor of theirs until the commit, the
    notes with fewer ancestors first (module docstring).

    Held FOR KEY SHARE, which conflicts with the erasure's FOR UPDATE and its
    DELETE and with nothing an ordinary edit takes: a person edits a note
    while an agent run that read it is still working. ``exclusive`` notes are
    held FOR NO KEY UPDATE instead, in the same order: a merge, which
    rewrites the two notes it joins.

    Refused as absent when one of the named notes is gone, unless
    ``require`` is false; an ancestor deleted for good is passed over."""
    strong = set(exclusive)
    named = set(note_ids) | strong
    if not named:
        return
    found = await ancestors(session, named)
    order = sorted(found, key=lambda n: (len(found[n]), str(n)))
    held: set[uuid.UUID] = set()
    for note_id in order:
        stmt = select(Note.id).where(Note.id == note_id)
        if note_id in strong:
            stmt = stmt.with_for_update(key_share=True)
        else:
            stmt = stmt.with_for_update(read=True, key_share=True)
        if (await session.execute(stmt)).scalar_one_or_none() is not None:
            held.add(note_id)
    if require and not named <= held:
        raise NotFoundError(MessageCode.NOTE_NOT_FOUND)


async def notes_named_by(
    session: AsyncSession, sources: Iterable[tuple[str, str]]
) -> set[uuid.UUID]:
    """The notes whose text these provenances name (:data:`NOTE_SOURCE_KINDS`),
    a part's being the note that holds it, live or in its part bin. The one
    place that reads a provenance as a note: a reader that kept its own list of
    kinds missed the titles when they became a source (docs/adr/0133).

    A note named directly is not checked to exist. A provenance that is not an
    id names no row."""
    note_ids: set[uuid.UUID] = set()
    part_ids: list[uuid.UUID] = []
    for kind, raw in sources:
        if kind not in NOTE_SOURCE_KINDS:
            continue
        try:
            value = uuid.UUID(raw)
        except ValueError:
            continue
        if kind == "note_part":
            part_ids.append(value)
        else:
            note_ids.add(value)
    note_ids.update((await _holders(session, part_ids)).values())
    return note_ids


async def cited_with_origins(
    session: AsyncSession, sources: Sequence[tuple[str, str]]
) -> list[tuple[str, str]]:
    """The provenance of a memory, with what its notes came from.

    A memory citing a note, a part of one or its title, holds text of what that note's
    text came from too: a distillation's source, the note a merged part left.
    Cited as well, so that the erasure of the origin of a distillation names
    the memory, and deletes it when nothing it cites is left."""
    out = list(dict.fromkeys(sources))
    note_ids = await notes_named_by(session, out)
    if not note_ids:
        return out
    existing = set(
        (await session.execute(select(Note.id).where(Note.id.in_(sorted(note_ids, key=str)))))
        .scalars()
        .all()
    )
    notes, messages = await lineage(session, existing)
    have = set(out)
    for note_id in sorted(notes, key=str):
        if ("note", str(note_id)) not in have:
            out.append(("note", str(note_id)))
    for message_id in sorted(messages, key=str):
        if ("email_message", str(message_id)) not in have:
            out.append(("email_message", str(message_id)))
    return out
