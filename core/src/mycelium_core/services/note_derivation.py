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

A generator whose model reads in the same request that writes (an agent run,
a Telegram assistant turn, an email draft) does not know in advance what it
will read: the model asks for a note, a search returns a snippet. It carries a
:class:`ReadSet` through the request, adds to it what enters the model's
context where it enters, and at each write holds it (:meth:`ReadSet.hold`) and
records it (:func:`record_reads`): a note it writes gets ``note_derivation``
rows for the notes and ``generation_source`` rows for the email messages;
a Telegram reply and a drafted email reply get ``generation_source`` rows.
The erasure follows both tables (``services.note_erasure``).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import ConflictError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.email import EmailMessage
from mycelium_core.models.memory_blob import BlobSource
from mycelium_core.models.note import Note
from mycelium_core.models.note_derivation import GenerationSource, NoteDerivation
from mycelium_core.models.note_part import NotePart, NotePartTrash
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
    """Record that a model wrote ``derived_note_id`` from these notes. A pair
    already recorded stays as it is: a model that rewrites a note it wrote
    from the same source records nothing new."""
    rows = [
        {"org_id": org_id, "source_note_id": source_id, "derived_note_id": derived_note_id}
        for source_id in sorted(set(source_note_ids) - {derived_note_id}, key=str)
    ]
    if rows:
        await session.execute(insert(NoteDerivation).values(rows).on_conflict_do_nothing())
    await session.flush()


@dataclass
class ReadSet:
    """What entered one request's model context: notes, with the text of
    each as it was read, and email messages. Built where the text enters the
    prompt, held and recorded where the request writes from it."""

    notes: dict[uuid.UUID, str] = field(default_factory=dict)
    email_messages: set[uuid.UUID] = field(default_factory=set)

    def __bool__(self) -> bool:
        return bool(self.notes or self.email_messages)

    def add_note(self, note_id: uuid.UUID, body: str) -> None:
        """A note whose text entered the context, with that text. The first
        reading is what entered; a later one does not replace it."""
        self.notes.setdefault(note_id, body)

    def rewrote(self, note_id: uuid.UUID, body: str) -> None:
        """The request itself wrote ``body`` into a note it had read: from
        here on that is the text the note is expected to hold."""
        if note_id in self.notes:
            self.notes[note_id] = body

    def add_message(self, message_id: uuid.UUID) -> None:
        self.email_messages.add(message_id)

    async def read_note(self, session: AsyncSession, note_id: uuid.UUID) -> None:
        """A note whose title or text entered the context, read now."""
        if note_id not in self.notes:
            self.add_note(note_id, await notes_svc.get_body(session, note_id=note_id))

    async def read_blobs(self, session: AsyncSession, blob_ids: Iterable[uuid.UUID]) -> None:
        """Memory blobs whose text entered the context: what each was written
        from (a note, a part of a note, an email message) entered with it.
        A provenance naming a row that no longer exists names nothing to hold."""
        ids = list(set(blob_ids))
        if not ids:
            return
        cited = (
            await session.execute(
                select(BlobSource.source_kind, BlobSource.source_id).where(
                    BlobSource.blob_id.in_(ids),
                    BlobSource.source_kind.in_(("note", "note_part", "email_message")),
                )
            )
        ).all()
        by_kind: dict[str, set[uuid.UUID]] = {
            "note": set(),
            "note_part": set(),
            "email_message": set(),
        }
        for kind, raw in cited:
            try:
                by_kind[kind].add(uuid.UUID(raw))
            except ValueError:
                continue  # a provenance that is not an id names no row
        note_ids = set(by_kind["note"])
        if by_kind["note_part"]:
            parts = list(by_kind["note_part"])
            for model in (NotePart, NotePartTrash):
                note_ids.update(
                    (await session.execute(select(model.note_id).where(model.id.in_(parts))))
                    .scalars()
                    .all()
                )
        if note_ids:
            existing = (
                (await session.execute(select(Note.id).where(Note.id.in_(list(note_ids)))))
                .scalars()
                .all()
            )
            for note_id in sorted(existing, key=str):
                await self.read_note(session, note_id)
        if by_kind["email_message"]:
            self.email_messages.update(
                (
                    await session.execute(
                        select(EmailMessage.id).where(
                            EmailMessage.id.in_(list(by_kind["email_message"])),
                            EmailMessage.erased_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )

    async def read_outputs(
        self, session: AsyncSession, *, telegram_job_ids: Iterable[uuid.UUID]
    ) -> None:
        """Earlier replies that entered the context (a conversation's prior
        turns): what they were written from entered with them."""
        ids = list(set(telegram_job_ids))
        if not ids:
            return
        rows = (
            await session.execute(
                select(
                    GenerationSource.source_note_id, GenerationSource.source_email_message_id
                ).where(GenerationSource.telegram_job_id.in_(ids))
            )
        ).all()
        for note_id, message_id in rows:
            if note_id is not None:
                await self.read_note(session, note_id)
            if message_id is not None:
                self.email_messages.add(message_id)

    async def hold(self, session: AsyncSession) -> None:
        """Before the request writes from what it read: hold every note and
        every email message, until the commit, and check they are still what
        was read (:func:`hold_sources` for the notes; a message is only ever
        changed by becoming a tombstone). Refused as absent or stale: the
        request writes nothing from what it read."""
        await hold_sources(session, read=self.notes)
        ids = sorted(self.email_messages, key=str)
        if not ids:
            return
        held = (
            (
                await session.execute(
                    select(EmailMessage.id, EmailMessage.erased_at)
                    .where(EmailMessage.id.in_(ids))
                    .order_by(EmailMessage.id)
                    .with_for_update(read=True)
                )
            )
            .tuples()
            .all()
        )
        if len(held) != len(ids) or any(erased is not None for _, erased in held):
            raise NotFoundError(MessageCode.EMAIL_MESSAGE_NOT_FOUND)


async def record_reads(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    reads: ReadSet,
    derived_note_id: uuid.UUID | None = None,
    telegram_job_id: uuid.UUID | None = None,
    email_job_id: uuid.UUID | None = None,
) -> None:
    """Record that a model wrote one output from ``reads``. Exactly one
    output is named. A note gets ``note_derivation`` rows for the notes it
    was written from; everything else is a ``generation_source`` row. Called
    after :meth:`ReadSet.hold`, in the same transaction."""
    outputs = [x for x in (derived_note_id, telegram_job_id, email_job_id) if x is not None]
    if len(outputs) != 1:
        raise ValueError("record_reads names exactly one output")
    note_sources = sorted(set(reads.notes) - {derived_note_id}, key=str)
    if derived_note_id is not None:
        await record(
            session, org_id=org_id, derived_note_id=derived_note_id, source_note_ids=note_sources
        )
        note_sources = []
    output = {
        "derived_note_id": derived_note_id,
        "telegram_job_id": telegram_job_id,
        "email_job_id": email_job_id,
    }
    rows = [
        {**output, "org_id": org_id, "source_note_id": n, "source_email_message_id": None}
        for n in note_sources
    ] + [
        {**output, "org_id": org_id, "source_note_id": None, "source_email_message_id": m}
        for m in sorted(reads.email_messages, key=str)
    ]
    if rows:
        await session.execute(insert(GenerationSource).values(rows).on_conflict_do_nothing())
    await session.flush()


async def derived_from_messages(
    session: AsyncSession, *, message_ids: Iterable[uuid.UUID]
) -> set[uuid.UUID]:
    """The notes a model wrote from any of these email messages."""
    ids = list(set(message_ids))
    if not ids:
        return set()
    return {
        n
        for n in (
            await session.execute(
                select(GenerationSource.derived_note_id).where(
                    GenerationSource.source_email_message_id.in_(ids),
                    GenerationSource.derived_note_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
        if n is not None
    }


async def outputs_from(
    session: AsyncSession,
    *,
    note_ids: Iterable[uuid.UUID],
    message_ids: Iterable[uuid.UUID],
) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """(Telegram assistant jobs, email responder jobs) whose reply a model
    wrote from any of these notes or email messages."""
    notes = list(set(note_ids))
    messages = list(set(message_ids))
    if not notes and not messages:
        return set(), set()
    rows = (
        await session.execute(
            select(GenerationSource.telegram_job_id, GenerationSource.email_job_id).where(
                or_(
                    GenerationSource.source_note_id.in_(notes),
                    GenerationSource.source_email_message_id.in_(messages),
                )
            )
        )
    ).all()
    return (
        {t for t, _ in rows if t is not None},
        {e for _, e in rows if e is not None},
    )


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
