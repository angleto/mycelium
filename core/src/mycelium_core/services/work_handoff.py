"""The handoff of a task's work: what whoever leaves it says to whoever
takes it next (docs/adr/0125).

It is a part of a note linked to the task as ``artifact``, not a record of its
own: a part whose body has the five headings, done, remaining, decided,
doubts and outside the hub (``handoff_form``). This module is the one place
that writes one (:func:`write`), reads the last one back (:func:`latest`) and
asks a model for one before it leaves a task (:func:`assert_written`).

Whose it is, who wrote it and when are never the text's word. They stand in
the activity row appended when the part's text became a handoff
(``note_part_rows``), which the database stamps with the worker of the call
(docs/adr/0115) and nobody rewrites: the task :func:`write` names, or, for a
text given the shape any other way, the one task its note was linked to as
``artifact`` at that moment. So a part typed with the note tools in the same
shape is a handoff too, attributed the same way. The note cannot say whose it
is: it is linked to as many tasks as link it, and two tasks sharing one read
back, and left with, each other's handoff. Nor can the links of today: when a
task is purged or unlinked, the one left alone on the note would inherit what
was never its own.

A handoff of no task is a part like any other, and :func:`of_no_task` finds
one standing in a task's notes, so that the refusal and the reader of the task
say so instead of passing over it.

What it was written on is recorded beside it (:func:`write`, migration 0105,
docs/adr/0126): the revision of the work note and the memories it refers to,
which :func:`basis` reads back. A part given the shape by hand has none.

Writing a handoff only into a note of the task's own is not enough by itself:
any note can be linked to a second task afterwards. It is done besides
(:func:`_note_to_write`), so that a handoff does not land in a document other
tasks work from.

What it does not do. It does not judge the content: a handoff that says
nothing true passes, and is the checker's to find. It does not know whether
the work went on after it was written: one handoff per worker and round is
asked for, not one per possession. A session that dies writes none, and what
remains is the last one it wrote before, partial or not. And it is not the
coordination handoff of docs/adr/0025 (``models.task_handoff``), a message
along a dependency edge.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy import ColumnElement, and_, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import ConflictError, NotFoundError, UnprocessableError
from mycelium_core.i18n import DEFAULT_LOCALE, MessageCode, catalogue_texts, render
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.models.entity_revision import EntityRevision
from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.models.memory_exposure import CitingKind
from mycelium_core.models.note import Note
from mycelium_core.models.note_link import NoteTaskLink
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.task import Task
from mycelium_core.models.task_move import TaskMove
from mycelium_core.models.user import User
from mycelium_core.models.work_handoff_basis import WorkHandoffBasis
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import contracts as contracts_svc
from mycelium_core.services import memory_exposures
from mycelium_core.services import note_links as note_links_svc
from mycelium_core.services import note_parts as parts_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services.handoff_form import (
    CURLY,
    HEADINGS,
    HandoffIn,
    HandoffSection,
    Sections,
    compose,
    parse,
)
from mycelium_core.services.note_part_rows import last_handoff_row

# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WorkHandoff:
    """A handoff as it is read back. ``worker_id`` is the worker the database
    recorded when the text became it, ``written_at`` that instant; the worker
    is None for a person's."""

    task_id: uuid.UUID
    note_id: uuid.UUID
    part_id: uuid.UUID
    written_at: dt.datetime
    updated_at: dt.datetime
    worker_id: uuid.UUID | None
    worker_label: str | None
    this_round: bool
    sections: Sections


def _of_this_round() -> ColumnElement[bool]:
    """The writing is of the task's current round: not before the move
    that began it, as a clause correlated on ``Task``.

    The round is ``Task.check_round`` (migration 0100): it moves when the work
    leaves a checking station or is reopened. Both are rows of ``task_moves``,
    the first a move from a station, the second the last move recorded under
    an earlier ``work_round``. Read from the moves, whose instant is the
    database's as the activity row's is."""
    began = (
        select(func.max(TaskMove.moved_at))
        .where(
            TaskMove.task_id == Task.id,
            TaskMove.kind == "move",
            or_(TaskMove.from_station.is_(True), TaskMove.work_round < Task.work_round),
        )
        .correlate(Task)
        .scalar_subquery()
    )
    return ActivityLog.ts >= func.coalesce(began, Task.created_at)


def _has_outside_heading() -> ColumnElement[bool]:
    """A cheap narrowing before :func:`parse`, so a long work note is not
    read whole to find its handoffs."""
    return or_(
        *(
            func.replace(NotePart.body, CURLY, "'").icontains(label, autoescape=True)
            for label in catalogue_texts(MessageCode.HANDOFF_OUTSIDE)
        )
    )


async def _find(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID,
    where: ColumnElement[bool] | None = None,
) -> WorkHandoff | None:
    """The last handoff of the task in the notes linked to it, by when it was
    written."""
    note_ids = await note_links_svc.notes_for_task(
        session, org_id=org_id, task_id=task_id, kinds=("artifact",)
    )
    if not note_ids:
        return None
    said = last_handoff_row()
    stmt = (
        select(NotePart, said.c.at, ActivityLog.worker_id, AgentWorker.label, _of_this_round())
        .select_from(NotePart)
        .join(Task, Task.id == task_id)
        .join(said, true())
        .join(ActivityLog, ActivityLog.id == said.c.origin)
        .outerjoin(AgentWorker, AgentWorker.id == ActivityLog.worker_id)
        .where(
            NotePart.note_id.in_(note_ids),
            said.c.task_id == str(task_id),
            _has_outside_heading(),
        )
        .order_by(said.c.at.desc(), NotePart.id)
    )
    if where is not None:
        stmt = stmt.where(where)
    for part, at, worker_id, label, this_round in (await session.execute(stmt)).all():
        sections = parse(part.body)
        if sections is not None:
            return WorkHandoff(
                task_id=task_id,
                note_id=part.note_id,
                part_id=part.id,
                written_at=at,
                updated_at=part.updated_at,
                worker_id=worker_id,
                worker_label=label,
                this_round=bool(this_round),
                sections=sections,
            )
    return None


@dataclass(frozen=True, slots=True)
class StrayHandoff:
    """A part in the form of a handoff that no task was recorded for."""

    note_id: uuid.UUID
    part_id: uuid.UUID


async def of_no_task(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID,
    since: WorkHandoff | None,
) -> StrayHandoff | None:
    """The last part in the task's notes that is a handoff and nobody's,
    become one or edited after ``since``, the task's own last one.

    It is told and never read as the task's. The case it exists for: a
    handoff typed by hand in a note several tasks share, or in one linked to
    the task only afterwards. Whoever typed it takes it for handed over, and
    the links of now would only guess that it was. A handoff written again
    under the task is newer, and ends the telling."""
    note_ids = await note_links_svc.notes_for_task(
        session, org_id=org_id, task_id=task_id, kinds=("artifact",)
    )
    if not note_ids:
        return None
    said = last_handoff_row()
    touched = func.greatest(NotePart.updated_at, said.c.at)
    stmt = (
        select(NotePart.note_id, NotePart.id, NotePart.body)
        .select_from(NotePart)
        # A handoff from before the rows, whose task nothing recorded says,
        # has none.
        .outerjoin(said, true())
        .where(NotePart.note_id.in_(note_ids), said.c.task_id.is_(None), _has_outside_heading())
        .order_by(touched.desc(), NotePart.id)
    )
    if since is not None:
        stmt = stmt.where(touched > since.written_at)
    for note_id, part_id, body in (await session.execute(stmt)).all():
        if parse(body) is not None:
            return StrayHandoff(note_id=note_id, part_id=part_id)
    return None


async def latest(
    session: AsyncSession, *, org_id: uuid.UUID, task_id: uuid.UUID
) -> WorkHandoff | None:
    """The last handoff written on the task, whoever wrote it and whichever
    round it is of: what the next one to take the task reads, whether the
    lease it was written under was released or expired."""
    return await _find(session, org_id=org_id, task_id=task_id)


def texts(sections: Sections) -> dict[str, Any]:
    """The texts of a handoff as its readers are given them, under the
    names they have there: what ``tasks.handoff_get`` and
    ``tasks.handoff_write`` answer, and what a cursor on one of them reads on
    (``read_text``), so the two cannot name a field differently."""
    text = sections.text
    return {
        "outside": [item.model_dump() for item in sections.outside],
        "outside_text": text[HandoffSection.outside],
        "done": text[HandoffSection.done],
        "remaining": text[HandoffSection.remaining],
        "decided": text[HandoffSection.decided],
        "doubts": text[HandoffSection.doubts],
    }


async def of_part(
    session: AsyncSession, *, org_id: uuid.UUID, task_id: uuid.UUID, part_id: uuid.UUID
) -> tuple[Sections, int]:
    """The handoff that ``part_id`` is, on the task ``task_id``, and the
    part's version: the part must be of the task's work note and have the
    form, anything else is not found. That the caller reads the task is the
    caller's to check first (``tasks.get_task``), as ``tasks.handoff_get``
    does: the task service imports this module."""
    part = await parts_svc.get_part(session, org_id=org_id, part_id=part_id)
    notes = await note_links_svc.notes_for_task(
        session, org_id=org_id, task_id=task_id, kinds=("artifact",)
    )
    sections = parse(part.body or "") if part.note_id in notes else None
    if sections is None:
        raise NotFoundError(MessageCode.NOTE_NOT_FOUND)
    return sections, part.version


#: The handoff's fields as a task's context quotes them: what lives outside
#: the hub first, then the rest in the order it is written. Outside first
#: because it is the one section that goes stale by itself: everything else
#: is as true as when it was written. Each name is the field's in
#: :func:`texts`, which is how ``read_text`` reads one on.
CONTEXT_ORDER: tuple[tuple[str, HandoffSection], ...] = (
    ("outside_text", HandoffSection.outside),
    ("done", HandoffSection.done),
    ("remaining", HandoffSection.remaining),
    ("decided", HandoffSection.decided),
    ("doubts", HandoffSection.doubts),
)


def context_entries(
    handoff: WorkHandoff, locale: str = DEFAULT_LOCALE
) -> list[tuple[str, str, str]]:
    """The handoff as a task's context carries it, as ``(field, heading,
    text)`` in :data:`CONTEXT_ORDER`: each text whole, as :func:`texts` has
    it, so a context that cuts one can give the cursor that reads it on."""
    text = handoff.sections.text
    return [
        (name, render(HEADINGS[section], locale), text[section]) for name, section in CONTEXT_ORDER
    ]


class NoBasis(StrEnum):
    """Why the notes a handoff was written on cannot be given with it."""

    #: Written before they were recorded, or shaped by hand with the note tools.
    unrecorded = "unrecorded"
    #: Recorded, and there were none: no other text in the work note and no
    #: memory named.
    empty = "empty"
    #: Recorded, and no longer all there: a part or a memory deleted since,
    #: or the revision past its retention.
    gone = "gone"


@dataclass(frozen=True, slots=True)
class BasisNote:
    """One part of the work note as it stood when the handoff was written."""

    title: str | None
    body: str


@dataclass(frozen=True, slots=True)
class Basis:
    """The notes a handoff was written on, all of them."""

    recorded_at: dt.datetime
    note_revision_id: uuid.UUID
    notes: tuple[BasisNote, ...]
    memories: tuple[MemoryBlob, ...]


async def memories_named(session: AsyncSession, *, part_id: uuid.UUID) -> list[uuid.UUID]:
    """The memories the handoff in ``part_id`` names as what it relies on;
    none when none was recorded."""
    named = await session.scalar(
        select(WorkHandoffBasis.memory_ids).where(WorkHandoffBasis.part_id == part_id)
    )
    return list(named or [])


async def basis(session: AsyncSession, *, handoff: WorkHandoff) -> Basis | NoBasis:
    """The notes ``handoff`` was written on, whole, or why there are none.

    Read from the revision, so a note edited since is given as its author had
    it. A part or a memory deleted since is not given back from history:
    somebody threw it away, and what is left is not what the handoff was
    written on. Other handoffs in the work note are not notes: giving an
    earlier one here would hand over, as the notes of this one, what
    the rule on failed rounds keeps out."""
    row = (
        await session.execute(
            select(WorkHandoffBasis).where(WorkHandoffBasis.part_id == handoff.part_id)
        )
    ).scalar_one_or_none()
    if row is None:
        return NoBasis.unrecorded
    snapshot = (
        await session.execute(
            select(EntityRevision.snapshot).where(EntityRevision.id == row.note_revision_id)
        )
    ).scalar_one_or_none()
    if snapshot is None:
        return NoBasis.gone
    written = [
        p
        for p in snapshot["parts"]
        if p["id"] != str(handoff.part_id) and p["body"].strip() and parse(p["body"]) is None
    ]
    part_ids = [uuid.UUID(p["id"]) for p in written]
    live = set(
        (await session.execute(select(NotePart.id).where(NotePart.id.in_(part_ids)))).scalars()
    )
    found = (
        await session.execute(
            select(MemoryBlob)
            .where(MemoryBlob.id.in_(row.memory_ids))
            .order_by(MemoryBlob.created_at, MemoryBlob.id)
        )
    ).scalars()
    memories = tuple(found.all())
    if live != set(part_ids) or len(memories) != len(row.memory_ids):
        return NoBasis.gone
    if not written and not memories:
        return NoBasis.empty
    return Basis(
        recorded_at=row.created_at,
        note_revision_id=row.note_revision_id,
        notes=tuple(BasisNote(title=p["title"], body=p["body"]) for p in written),
        memories=memories,
    )


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


async def _note_to_write(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, task_id: uuid.UUID
) -> uuid.UUID:
    """The oldest note linked to the task alone, created when it has none. One
    the caller may not write (promoted, or protected from an agent) is passed
    over for another of the task's, or a new one: a model that could not
    write its handoff could not leave the task. One linked to another task as
    well is passed over the same way: it is the other task's document too."""
    linked = await note_links_svc.notes_for_task(
        session, org_id=org_id, task_id=task_id, kinds=("artifact",)
    )
    if not linked:
        note = await notes_svc.get_or_create_work_note(
            session, org_id=org_id, actor_id=actor_id, task_id=task_id
        )
        return note.id
    stmt = (
        select(Note.id)
        .where(
            Note.id.in_(linked),
            Note.promoted_at.is_(None),
            ~select(NoteTaskLink.id)
            .where(
                NoteTaskLink.note_id == Note.id,
                NoteTaskLink.kind == "artifact",
                NoteTaskLink.task_id != task_id,
            )
            .exists(),
        )
        .order_by(Note.created_at, Note.id)
        .limit(1)
    )
    if (await caller_svc.current(session)).is_model:
        stmt = stmt.where(Note.protected.is_(False))
    writable = (await session.execute(stmt)).scalar_one_or_none()
    if writable is not None:
        return writable
    note = await notes_svc.create_note_for_task(
        session, org_id=org_id, actor_id=actor_id, task_id=task_id
    )
    return note.id


async def write(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    handoff: HandoffIn,
) -> WorkHandoff:
    """Append a handoff to the task's work note, under the call's worker.

    It can be written at any moment of the work, and again: the last one is
    what the next reader gets. Written in the language of the person the
    caller acts for, whose note it is. An assertion it names must be one of
    the contract's, and a memory it names one the caller can read."""
    memory_ids = list(dict.fromkeys(handoff.memory_ids))
    if memory_ids:
        known_ids = set(
            (
                await session.execute(select(MemoryBlob.id).where(MemoryBlob.id.in_(memory_ids)))
            ).scalars()
        )
        if known_ids != set(memory_ids):
            raise NotFoundError(MessageCode.MEMORY_NOT_FOUND)
    named = {i.assertion for i in handoff.done if i.assertion is not None}
    if named:
        revision = await contracts_svc.in_force(session, task_id=task_id)
        known = {int(a["number"]) for a in revision.assertions} if revision is not None else set()
        if unknown := named - known:
            raise UnprocessableError(
                MessageCode.TASK_HANDOFF_ASSERTION_UNKNOWN,
                numbers=", ".join(str(n) for n in sorted(unknown)),
            )
    language = (
        await session.execute(select(User.language).where(User.id == actor_id))
    ).scalar_one_or_none()
    locale = language or DEFAULT_LOCALE
    body = compose(handoff, locale)
    read_back = parse(body)
    if read_back is None or read_back.outside != tuple(handoff.outside):
        # A code fence left open swallows the headings after it.
        raise UnprocessableError(MessageCode.TASK_HANDOFF_UNREADABLE)
    part = await parts_svc.create_part(
        session,
        org_id=org_id,
        actor_id=actor_id,
        note_id=await _note_to_write(session, org_id=org_id, actor_id=actor_id, task_id=task_id),
        title=render(MessageCode.HANDOFF_TITLE, locale),
        body=body,
        for_task_id=task_id,
    )
    written = await _find(session, org_id=org_id, task_id=task_id, where=NotePart.id == part.id)
    if written is None:
        raise UnprocessableError(MessageCode.TASK_HANDOFF_UNREADABLE)
    # The revision the part's creation has just written: the note as it stands
    # with the handoff in it, whatever is edited afterwards.
    revision_id = (
        await session.execute(
            select(EntityRevision.id)
            .where(
                EntityRevision.entity_kind == "note",
                EntityRevision.entity_id == part.note_id,
                EntityRevision.snapshot.contains({"parts": [{"id": str(part.id)}]}),
            )
            .order_by(EntityRevision.last_edit_at.desc(), EntityRevision.id)
            .limit(1)
        )
    ).scalar_one()
    session.add(
        WorkHandoffBasis(
            org_id=org_id, part_id=part.id, note_revision_id=revision_id, memory_ids=memory_ids
        )
    )
    await session.flush()
    # The memories the work rests on, named in a list beside the text: as much
    # a use of them as an ``@`` in it.
    await memory_exposures.cited(
        session,
        org_id=org_id,
        source_kind=CitingKind.note_part,
        source_id=part.id,
        blob_ids=memory_ids,
        task_id=task_id,
    )
    return written


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


async def assert_written(
    session: AsyncSession, *, org_id: uuid.UUID, task_id: uuid.UUID, worker_id: uuid.UUID | None
) -> None:
    """Refuse a model that leaves the task with no handoff of its own in this
    round. Asked where a model passes work on for checking
    (``tasks.set_state``) or gives a task back (``task_leases.release``,
    ``agent_workers.close_worker``). A person and the system are not asked.

    Its own: made one by ``worker_id``, read from the activity row of that
    write. Editing somebody else's does not make it one's own, nor does
    putting one back from a revision. A
    model with no worker (none was asked of it) is matched by its credential,
    so it is never asked for something it has no way to write.

    When a handoff nobody's stands in the task's notes the refusal names it:
    whoever typed it there believes it is written."""
    caller = await caller_svc.current(session)
    if not caller.is_model:
        return
    mine = (
        ActivityLog.worker_id == worker_id
        if worker_id is not None
        else and_(
            ActivityLog.worker_id.is_(None),
            ActivityLog.actor_kind == caller.kind,
            ActivityLog.actor_subject_id.is_not_distinct_from(caller.subject_id),
        )
    )
    await session.flush()
    found = await _find(session, org_id=org_id, task_id=task_id, where=and_(mine, _of_this_round()))
    if found is not None:
        return
    last = await latest(session, org_id=org_id, task_id=task_id)
    stray = await of_no_task(session, org_id=org_id, task_id=task_id, since=last)
    if stray is not None:
        raise ConflictError.worded(
            MessageCode.TASK_HANDOFF_MISSING,
            MessageCode.TASK_HANDOFF_MISSING_OF_NO_TASK,
            task_id=str(task_id),
            note_id=str(stray.note_id),
            part_id=str(stray.part_id),
        )
    raise ConflictError(MessageCode.TASK_HANDOFF_MISSING, task_id=str(task_id))


__all__ = [
    "CONTEXT_ORDER",
    "Basis",
    "BasisNote",
    "NoBasis",
    "StrayHandoff",
    "WorkHandoff",
    "assert_written",
    "basis",
    "context_entries",
    "latest",
    "of_no_task",
    "of_part",
    "texts",
    "write",
]
