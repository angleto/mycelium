"""The sources of Oggi that no other service answered per person (task
dae41bb8): the tasks a person verifies, the tasks assigned to them lately,
today's agenda, and the notes whose work is all closed.

Each function answers for ONE person, the one the credential acts for, and
reads only; ``operations.today`` composes them with the sources other
services already answer (sessions, escalations, confirmations, comments,
handoffs, offers, proposals) and orders the whole with ``services.attention``.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.models.annotation import Annotation
from mycelium_core.models.entity_revision import EntityRevision
from mycelium_core.models.identity import Identity
from mycelium_core.models.note import Note
from mycelium_core.models.note_link import NoteTaskLink
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.task import Task
from mycelium_core.models.task_move import TaskMove
from mycelium_core.models.user import User
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import note_inert
from mycelium_core.services.note_effective import effective_note_clause
from mycelium_core.timewindow import resolve_tz

#: How long a task assigned to the person stays in "addressed to you". A
#: week, because the row has no "seen" mark of its own: it is the span of a
#: weekly look at what came in, and past it the task is on the board like
#: any other. Not measured against the person's habits.
ASSIGNED_RECENTLY = dt.timedelta(days=7)

#: The revision actor kind of a person acting in their own name
#: (``entity_revisions._read_actor_context``): an assignment they made to
#: themselves is not something addressed to them.
_HUMAN_DIRECT = "human_direct"


@dataclass(frozen=True, slots=True)
class Person:
    """Who Oggi answers for: the user, their identity in the workspace (None
    when they never had one, so nothing can be assigned to them), the
    language and the timezone they chose."""

    user_id: uuid.UUID
    identity_id: uuid.UUID | None
    language: str
    tz: dt.tzinfo


async def person(session: AsyncSession, *, org_id: uuid.UUID, user_id: uuid.UUID) -> Person:
    """The person a credential acts for. Reads only: an identity that does
    not exist yet is not created by a read (``identities.ensure_for_user``
    is the write that does)."""
    row = (
        await session.execute(select(User.language, User.timezone).where(User.id == user_id))
    ).one_or_none()
    identity_id = (
        await session.execute(
            select(Identity.id).where(Identity.org_id == org_id, Identity.user_id == user_id)
        )
    ).scalar_one_or_none()
    return Person(
        user_id=user_id,
        identity_id=identity_id,
        language=(row.language if row is not None else None) or "en",
        tz=resolve_tz(row.timezone if row is not None else None),
    )


def _open_state() -> ColumnElement[bool]:
    """The task is in a state that does not close the work."""
    return (
        select(WorkflowState.closes_work)
        .where(WorkflowState.id == Task.state_id)
        .scalar_subquery()
        .is_(False)
    )


def _live() -> tuple[ColumnElement[bool], ...]:
    return (Task.deleted_at.is_(None), Task.is_archived.is_(False))


async def verifying(
    session: AsyncSession, *, org_id: uuid.UUID, identity_id: uuid.UUID, limit: int
) -> list[tuple[Task, dt.datetime]]:
    """The tasks in a checking station whose verifier is this person, the
    round only they close (``tasks.set_verifier``), oldest arrival first,
    each with when it arrived there (its last move into the state)."""
    arrived = (
        select(func.max(TaskMove.moved_at))
        .where(TaskMove.task_id == Task.id, TaskMove.into_state_id == Task.state_id)
        .scalar_subquery()
    )
    since = func.coalesce(arrived, Task.updated_at)
    rows = (
        await session.execute(
            select(Task, since)
            .join(WorkflowState, WorkflowState.id == Task.state_id)
            .where(
                Task.org_id == org_id,
                *_live(),
                Task.verifier_id == identity_id,
                WorkflowState.checks_work.is_(True),
            )
            .order_by(since, Task.id)
            .limit(limit)
        )
    ).all()
    return [(t, at) for t, at in rows]


async def assigned_recently(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    who: Person,
    now: dt.datetime,
    limit: int,
) -> list[tuple[Task, dt.datetime]]:
    """The open tasks assigned to this person in the last
    :data:`ASSIGNED_RECENTLY`, by anyone but the person acting in their own
    name, newest assignment first, each with when it was assigned.

    There is no assignment column: when is read from the task's revisions,
    the last one that changed ``assignee_id``, and from its creation when no
    revision did (a task created with its assignee). Who assigned is that
    revision's actor, or the task's creator."""
    if who.identity_id is None:
        return []
    window = now - ASSIGNED_RECENTLY
    last_change = (
        select(
            EntityRevision.entity_id.label("task_id"),
            func.max(EntityRevision.last_edit_at).label("at"),
        )
        .where(
            EntityRevision.org_id == org_id,
            EntityRevision.entity_kind == "task",
            EntityRevision.changed_fields.contains(["assignee_id"]),
        )
        .group_by(EntityRevision.entity_id)
        .subquery()
    )
    by_self = (
        select(EntityRevision.id)
        .where(
            EntityRevision.entity_id == Task.id,
            EntityRevision.entity_kind == "task",
            EntityRevision.last_edit_at == last_change.c.at,
            EntityRevision.actor_id == who.user_id,
            EntityRevision.actor_kind == _HUMAN_DIRECT,
        )
        .exists()
    )
    assigned_at = func.coalesce(last_change.c.at, Task.created_at)
    rows = (
        await session.execute(
            select(Task, assigned_at)
            .outerjoin(last_change, last_change.c.task_id == Task.id)
            .where(
                Task.org_id == org_id,
                *_live(),
                _open_state(),
                Task.assignee_id == who.identity_id,
                assigned_at >= window,
                or_(
                    and_(last_change.c.at.is_not(None), ~by_self),
                    and_(
                        last_change.c.at.is_(None),
                        or_(
                            Task.created_by_identity_id.is_(None),
                            Task.created_by_identity_id != who.identity_id,
                        ),
                    ),
                ),
            )
            .order_by(assigned_at.desc(), Task.id)
            .limit(limit)
        )
    ).all()
    return [(t, at) for t, at in rows]


def day_bounds(now: dt.datetime, tz: dt.tzinfo) -> tuple[dt.datetime, dt.datetime]:
    """Today in the person's timezone, as a half-open UTC interval."""
    local = now.astimezone(tz).date()
    start = dt.datetime.combine(local, dt.time(0, 0), tzinfo=tz)
    return start.astimezone(dt.UTC), (start + dt.timedelta(days=1)).astimezone(dt.UTC)


async def agenda(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    who: Person,
    now: dt.datetime,
    limit: int,
) -> list[Task]:
    """The open tasks of this person (owned, or assigned to them) that start
    or fall due today in their timezone, earliest first. A date-only due
    date is stored as 23:59:59 of that day in the owner's timezone
    (``timewindow.end_of_day``), so it falls inside the same day here."""
    start, end = day_bounds(now, who.tz)
    mine = [Task.owner_id == who.user_id]
    if who.identity_id is not None:
        mine.append(Task.assignee_id == who.identity_id)
    when = func.coalesce(Task.start_at, Task.due_date)
    return list(
        (
            await session.execute(
                select(Task)
                .where(
                    Task.org_id == org_id,
                    *_live(),
                    _open_state(),
                    or_(*mine),
                    or_(
                        and_(Task.start_at >= start, Task.start_at < end),
                        and_(Task.due_date >= start, Task.due_date < end),
                    ),
                )
                .order_by(when, Task.id)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )


async def work_closed_notes(
    session: AsyncSession, *, org_id: uuid.UUID, user_id: uuid.UUID, limit: int
) -> list[Note]:
    """The notes whose linked work is all closed (``note_inert.work_closed``,
    the garden's "to decide"), narrowed to those with at least one linked
    task this person owns: a note carries no author, and the person who
    answers for the work is the one who decides what the note becomes.
    Most recently touched first."""
    owned = (
        select(NoteTaskLink.note_id)
        .join(Task, Task.id == NoteTaskLink.task_id)
        .where(NoteTaskLink.org_id == org_id, Task.owner_id == user_id)
    )
    return list(
        (
            await session.execute(
                select(Note)
                .where(
                    effective_note_clause(),
                    Note.is_archived.is_(False),
                    note_inert.work_closed(org_id),
                    Note.id.in_(owned),
                )
                .order_by(Note.updated_at.desc(), Note.id)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )


@dataclass(frozen=True, slots=True)
class CommentDoc:
    """Where an assigned comment lives: the task or the note that holds it,
    with that document's title, so a row can say where and open it there."""

    doc_kind: Literal["task_description", "note_part"]
    task_id: uuid.UUID | None
    note_id: uuid.UUID | None
    title: str | None


async def comment_docs(
    session: AsyncSession, annotations: list[Annotation]
) -> dict[uuid.UUID, CommentDoc]:
    """The document of each annotation: a task description names its task,
    a note part its note (through the part)."""
    task_ids = {a.task_id for a in annotations if a.task_id is not None}
    part_ids = {a.note_part_id for a in annotations if a.note_part_id is not None}
    tasks = (
        dict(
            (await session.execute(select(Task.id, Task.title).where(Task.id.in_(task_ids))))
            .tuples()
            .all()
        )
        if task_ids
        else {}
    )
    parts = (
        {
            pid: (nid, title)
            for pid, nid, title in (
                await session.execute(
                    select(NotePart.id, Note.id, Note.title)
                    .join(Note, Note.id == NotePart.note_id)
                    .where(NotePart.id.in_(part_ids))
                )
            ).tuples()
        }
        if part_ids
        else {}
    )
    out: dict[uuid.UUID, CommentDoc] = {}
    for a in annotations:
        if a.task_id is not None:
            out[a.id] = CommentDoc("task_description", a.task_id, None, tasks.get(a.task_id))
        elif a.note_part_id is not None and a.note_part_id in parts:
            nid, title = parts[a.note_part_id]
            out[a.id] = CommentDoc("note_part", None, nid, title)
    return out


async def last_moved(
    session: AsyncSession, task_ids: list[uuid.UUID]
) -> dict[uuid.UUID, dt.datetime]:
    """When each task last moved between states: how long a task that waits
    for a person has waited, where nothing more precise is recorded."""
    if not task_ids:
        return {}
    return dict(
        (
            await session.execute(
                select(TaskMove.task_id, func.max(TaskMove.moved_at))
                .where(TaskMove.task_id.in_(task_ids))
                .group_by(TaskMove.task_id)
            )
        )
        .tuples()
        .all()
    )
