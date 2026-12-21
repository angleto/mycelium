"""The one place the text of a note part is written, inserted or changed, and
the record of whose handoff it is when that text becomes one (task 210eddd0,
docs/adr/0125).

A part is not born a handoff: a plan written for one task can be edited into
the handoff of another. So the question whose it is is asked when a write gives
the text the shape (``handoff_form.parse``) it did not have, and answered from
what is known at that moment:

- the task the writer names (:class:`WrittenFor`, ``work_handoff.write``);
- otherwise the only task the note is linked to as ``artifact``;
- otherwise nobody: the note has no task, or several.

The answer is an activity row of the part, action ``handoff``, appended in the
transaction of the write: ``task_id`` (null for nobody), ``n``, ``at`` and, for
a row that repeats an earlier answer, ``of``. The row with the highest ``n`` is
in force. A write that keeps the shape adds none, so a handoff corrected by
hand stays whose it was; one that removes it adds none either, because what is
not a handoff now is read from the text; and one that gives it again is a new
answer. Links, purges, the bin and a merge change no text and add none.

``n`` orders the rows of one part. It is one more than the last, read under the
part's row lock, because neither thing at hand orders them: ``ts`` is the
transaction's, one for all its writes, and ``note_part.version`` is not raised
by an edit of the note's body and can go back when a revision puts a part in
again. ``at`` is the clock at the write and orders the handoffs of a task,
which stand in different parts, two written in one transaction included. An
answer that is repeated keeps its ``at``, so an old handoff put back does not
pass a newer one.

A revision of the note is the one text that comes with an answer of its own:
its snapshot has, for every part, the id of the row in force
(:func:`handoff_rows_in_force`, ``entity_revisions.snapshot_note``), and
putting it back repeats that row (:class:`FromRevision`) instead of asking the
links of today, which would give an old handoff of one task to another. ``of``
is the row whose worker and instant are those of the writing, so a restore is
nobody's writing of a handoff in this round. An id that is no such row of the
same part in the same workspace, or one the part was purged after, is no
answer: the text put back is nobody's handoff.

What it cannot know: a handoff overwritten in one write by the text of
another's keeps the shape, and nothing in the text names a task, so it stays
whose it was. The next reader of the first task is given the second's text; the
second task has none, is refused, and is not told of this part.

Tests search the source for a part's text written anywhere else.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import FromClause, func, select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.types import DateTime

from mycelium_core.concurrency import optimistic_update
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.note_link import NoteTaskLink
from mycelium_core.models.note_part import NotePart, NotePartTrash
from mycelium_core.services import audit
from mycelium_core.services.handoff_form import parse

#: The action of the row. In no list of what counts as work on a note
#: (``note_touch``), and written beside the row of the write it is about, by
#: the same caller at the same instant, for the readers that count every row.
HANDOFF_ACTION = "handoff"
#: What tells whether a part was destroyed, in the order the rows of one
#: transaction are read in.
_AFTERLIFE = ("trash", "restore", HANDOFF_ACTION, "delete", "purge")


@dataclass(frozen=True, slots=True)
class WrittenFor:
    """The writer says which task the handoff is of."""

    task_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class FromRevision:
    """The text is a snapshot's; ``row`` is the answer it was taken with,
    None in one taken before snapshots carried it."""

    row: uuid.UUID | None


@dataclass(frozen=True, slots=True)
class FromBin:
    """The part comes back as it left, and so does whose it is."""


Source = WrittenFor | FromRevision | FromBin


@dataclass(frozen=True, slots=True)
class PartIdentity:
    """What a part that is put back returns with."""

    id: uuid.UUID
    version: int


def snapshot_row(value: object) -> FromRevision:
    """The answer a snapshot's part carries, as it stands in the JSON."""
    try:
        return FromRevision(uuid.UUID(str(value)))
    except ValueError:
        return FromRevision(None)


def last_handoff_row() -> FromClause:
    """The row in force of each ``NotePart`` of the statement, to join
    laterally: its ``id``, ``task_id`` (text, null for nobody), ``at``,
    ``n``, and ``origin``, the row whose worker and ``ts`` are the
    writing's."""
    row = aliased(ActivityLog)
    n = row.diff["n"].as_integer()
    return (
        select(
            row.id.label("id"),
            row.diff["task_id"].astext.label("task_id"),
            row.diff["at"].astext.cast(DateTime(timezone=True)).label("at"),
            n.label("n"),
            func.coalesce(row.diff["of"].astext.cast(PG_UUID(as_uuid=True)), row.id).label(
                "origin"
            ),
        )
        .where(
            row.org_id == NotePart.org_id,
            row.entity == "note_part",
            row.entity_id == NotePart.id,
            row.action == HANDOFF_ACTION,
        )
        .order_by(n.desc())
        .limit(1)
        .correlate(NotePart)
        .lateral("last_handoff_row")
    )


async def handoff_rows_in_force(
    session: AsyncSession, *, org_id: uuid.UUID, part_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    """The id of the row in force of each part that has one, whether or not
    its text is a handoff now."""
    if not part_ids:
        return {}
    n = ActivityLog.diff["n"].as_integer()
    rows = await session.execute(
        select(ActivityLog.entity_id, ActivityLog.id)
        .where(
            ActivityLog.org_id == org_id,
            ActivityLog.entity == "note_part",
            ActivityLog.entity_id.in_(part_ids),
            ActivityLog.action == HANDOFF_ACTION,
        )
        .order_by(ActivityLog.entity_id, n.desc())
        .distinct(ActivityLog.entity_id)
    )
    return {part_id: row_id for part_id, row_id in rows if part_id is not None}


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


async def _purged_since(session: AsyncSession, answer: ActivityLog) -> bool:
    """Whether the part of ``answer`` was destroyed after it: outright, or by
    whatever empties the bin, which no row of the part says. The second is
    seen in what is missing, a part that went to the bin, is not there and
    never came back from it."""
    rows = (
        await session.execute(
            select(ActivityLog.action, ActivityLog.ts).where(
                ActivityLog.org_id == answer.org_id,
                ActivityLog.entity == "note_part",
                ActivityLog.entity_id == answer.entity_id,
                ActivityLog.action.in_(_AFTERLIFE),
                ActivityLog.ts >= answer.ts,
                ActivityLog.id != answer.id,
            )
        )
    ).all()
    in_bin = False
    # Rows of one transaction tie: a return from the bin is recorded beside
    # the handoff it brings back.
    for action, _ in sorted(rows, key=lambda r: (r.ts, _AFTERLIFE.index(r.action))):
        if action == "restore":
            in_bin = False
        elif action in ("delete", "purge") or in_bin:
            return True
        else:
            in_bin = action == "trash"
    if not in_bin:
        return False
    still_there = select(NotePartTrash.id).where(NotePartTrash.id == answer.entity_id)
    return (await session.execute(still_there)).scalar_one_or_none() is None


async def _answer_of(
    session: AsyncSession, *, org_id: uuid.UUID, part_id: uuid.UUID, row_id: uuid.UUID
) -> ActivityLog | None:
    """The row a snapshot names, when it is one of this part's answers and
    the part was not purged since."""
    answer = (
        await session.execute(
            select(ActivityLog).where(
                ActivityLog.id == row_id,
                ActivityLog.org_id == org_id,
                ActivityLog.entity == "note_part",
                ActivityLog.entity_id == part_id,
                ActivityLog.action == HANDOFF_ACTION,
            )
        )
    ).scalar_one_or_none()
    return None if answer is None or await _purged_since(session, answer) else answer


async def _record_handoff(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    note_id: uuid.UUID,
    part_id: uuid.UUID,
    before: str | None,
    after: str,
    source: Source | None,
) -> None:
    """Append the row when this write made the text a handoff. Called with
    the part's row locked, or inserted by this transaction."""
    if isinstance(source, FromBin) or parse(after) is None:
        return
    if not isinstance(source, FromRevision) and before is not None and parse(before) is not None:
        return
    in_force = (
        await session.execute(
            select(ActivityLog.id, ActivityLog.diff["n"].as_integer())
            .where(
                ActivityLog.org_id == org_id,
                ActivityLog.entity == "note_part",
                ActivityLog.entity_id == part_id,
                ActivityLog.action == HANDOFF_ACTION,
            )
            .order_by(ActivityLog.diff["n"].as_integer().desc())
            .limit(1)
        )
    ).one_or_none()
    last_id, last_n = (None, 0) if in_force is None else in_force
    now: dt.datetime = (await session.execute(select(func.clock_timestamp()))).scalar_one()
    diff: dict[str, Any] = {"task_id": None, "at": now.isoformat()}
    if isinstance(source, FromRevision):
        if before == after and source.row in (None, last_id):
            # The restore was of another part, or of the title: this text is
            # the one the row in force is about.
            return
        answer = (
            None
            if source.row is None
            else await _answer_of(session, org_id=org_id, part_id=part_id, row_id=source.row)
        )
        if answer is not None:
            said: Mapping[str, Any] = answer.diff or {}
            diff = {
                "task_id": said.get("task_id"),
                "at": said["at"],
                "of": said.get("of") or str(answer.id),
            }
    else:
        task_id = (
            source.task_id if source is not None else await _only_task_of(session, note_id=note_id)
        )
        diff["task_id"] = None if task_id is None else str(task_id)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="note_part",
        entity_id=part_id,
        action=HANDOFF_ACTION,
        diff={**diff, "n": last_n + 1},
    )


async def _locked_body(session: AsyncSession, part_id: uuid.UUID) -> str | None:
    """The body as it stands committed, and the row held until the end of the
    transaction. The instance the session has may be older: an edit of the
    note's body does not raise the part's version, so the version check of the
    write that follows would not notice."""
    return (
        await session.execute(select(NotePart.body).where(NotePart.id == part_id).with_for_update())
    ).scalar_one_or_none()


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
    source: Source | None = None,
    returning: PartIdentity | None = None,
    merged_from_note_id: uuid.UUID | None = None,
) -> NotePart:
    """Insert a part, ``returning`` one under the id and version it had. A
    caller that links the note in the same transaction links it first."""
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
    if returning is not None:
        part.id, part.version = returning.id, returning.version
    session.add(part)
    await session.flush()
    await _record_handoff(
        session,
        org_id=org_id,
        actor_id=actor_id,
        note_id=note_id,
        part_id=part.id,
        before=None,
        after=body,
        source=source,
    )
    return part


async def update_part_fields(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    part: NotePart,
    expected_version: int,
    values: dict[str, Any],
) -> int:
    """``optimistic_update`` of a part, whose ``values`` may have a body.
    Returns the new version."""
    before = await _locked_body(session, part.id) if "body" in values else None
    version = await optimistic_update(
        session, NotePart, pk=part.id, expected_version=expected_version, values=values
    )
    if "body" in values:
        await _record_handoff(
            session,
            org_id=org_id,
            actor_id=actor_id,
            note_id=part.note_id,
            part_id=part.id,
            before=before,
            after=values["body"],
            source=None,
        )
    return version


async def overwrite_body(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    part: NotePart,
    body: str,
    source: Source | None = None,
) -> None:
    """Set the body of a part under the note's own version check, for the
    edits of a note as a whole. What else the caller changed on the instance
    is written with it."""
    before = await _locked_body(session, part.id)
    # Compared with what is stored, not with what the instance was loaded
    # with: an equal value would write nothing.
    set_committed_value(part, "body", before)
    part.body = body
    await session.flush()
    await _record_handoff(
        session,
        org_id=org_id,
        actor_id=actor_id,
        note_id=part.note_id,
        part_id=part.id,
        before=before,
        after=body,
        source=source,
    )


__all__ = [
    "HANDOFF_ACTION",
    "FromBin",
    "FromRevision",
    "PartIdentity",
    "Source",
    "WrittenFor",
    "handoff_rows_in_force",
    "insert_part",
    "last_handoff_row",
    "overwrite_body",
    "snapshot_row",
    "update_part_fields",
]
