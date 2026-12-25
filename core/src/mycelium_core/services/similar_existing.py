"""What a new task or note resembles among those that already exist
(task afcfc1b2, docs/adr/0136).

Whoever creates one is told in the answer, without a second call, and is
never stopped. What is told depends on who reads it:

- **a model** gets the nearest :data:`LIMIT`, with no threshold. The order
  finds a duplicate and a threshold does not: the most similar pairs are
  series (weekly meetings, numbered chapters), which a cosine cannot tell
  from duplicates and a reader of the titles can.
- **a person** gets only what is at or above a threshold, usually nothing.

None is "not compared": the embedder did not answer in time, the item is out
of the index or has no title, or the caller may not read items of that kind.
An empty list is "compared, and nothing to say".

The signal is the vector the index holds anyway: title and description for a
task, the title for a note (docs/adr/0133). The perimeter is the caller's
session: the whole workspace unless the request named a project.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Select,
    String,
    Subquery,
    all_,
    cast,
    func,
    literal,
    select,
)
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.models.note import Note
from mycelium_core.models.note_title_index_pointer import NoteTitleIndexPointer
from mycelium_core.models.task import Task
from mycelium_core.models.task_index_pointer import TaskIndexPointer
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import caller, note_title_search, task_search
from mycelium_core.services.index_ahead import Embedded
from mycelium_core.services.note_effective import effective_note_clause

logger = logging.getLogger(__name__)

#: How many a creation is told about. A known duplicate was among the first
#: three in 21 of 25 cases, and the fourth and fifth added none
#: (docs/adr/0136, 2026-12-25).
LIMIT = 3

#: Cosine (bge-m3, normalised vectors) at or above which a person is told.
#:
#: Read on this project's own workspace on 2026-12-25 (docs/adr/0136), as the
#: value the nearest earlier item reaches for about one creation in twenty.
#: For a task, a title alone (what a person files) against title and
#: description, 2,321 tasks: at 0.70, 9 of 25 known duplicates and 4% of the
#: other creations. For a note, title against titles, 545 notes: at 0.90, 5%
#: of the creations.
#:
#: Not covered: how many duplicate notes that finds, because no sample of them
#: exists, and what is above it is mostly numbered series. Read them again
#: when the embedding model changes: a cosine of another model is another
#: scale.
PERSON_MIN_SIMILARITY_TASK = 0.70
PERSON_MIN_SIMILARITY_NOTE = 0.90

# For the rest of the transaction. The filters run while the vector index is
# walked, not after it gave its first rows, or they could leave none. And the
# plan is made for the workspace at hand: from the sixth call on a connection
# Postgres would take one plan for all, blind to its size and to how few rows
# are asked for, and that plan reads every vector.
_SETTINGS = (
    "SELECT set_config('hnsw.iterative_scan', 'strict_order', true), "
    "set_config('plan_cache_mode', 'force_custom_plan', true)"
)

# The first eight digits of an id, as a text cites one: ``@afcfc1b2``, the
# bare code, or the full uuid it opens.
_CITED = re.compile(r"(?<![0-9a-f])[0-9a-f]{8}(?![0-9a-f])")


@dataclass(frozen=True, slots=True)
class Similar:
    id: uuid.UUID
    title: str
    #: The name of a task's state; a note has none.
    state: str | None = None


async def to_task(session: AsyncSession, task: Task, *, may_read: bool) -> list[Similar] | None:
    """What ``task``, just created in this transaction, resembles.

    ``may_read`` is whether the caller's credential reads tasks: one that only
    writes them is not shown other people's titles."""
    if not may_read:
        return None
    embedded = await task_search.vector_ahead_of_index(session, task.id)
    dist = _distance(embedded)
    if embedded is None or dist is None:
        return None
    near = _nearest(
        select(Task.id, Task.title, Task.state_id, dist.label("dist"))
        .join(TaskIndexPointer, TaskIndexPointer.task_id == Task.id)
        .join(MemoryBlob, MemoryBlob.id == TaskIndexPointer.blob_id)
        .where(
            Task.org_id == task.org_id,
            Task.id != task.id,
            Task.id.is_distinct_from(task.parent_task_id),
            Task.deleted_at.is_(None),
            _not_cited(Task.id, task.title, task.description),
        ),
        dist,
        embedded,
    )
    stmt = select(near.c.id, near.c.title, WorkflowState.name, near.c.dist).join(
        WorkflowState, WorkflowState.id == near.c.state_id
    )
    return await _told(session, stmt, near, person_floor=PERSON_MIN_SIMILARITY_TASK)


async def to_note(
    session: AsyncSession, note: Note, *, text: str | None, may_read: bool
) -> list[Similar] | None:
    """What ``note``, just created in this transaction with body ``text``,
    resembles: its title against the titles of the others."""
    if not may_read:
        return None
    embedded = await note_title_search.vector_ahead_of_index(session, note)
    dist = _distance(embedded)
    if embedded is None or dist is None:
        return None
    near = _nearest(
        select(Note.id, Note.title, dist.label("dist"))
        .join(NoteTitleIndexPointer, NoteTitleIndexPointer.note_id == Note.id)
        .join(MemoryBlob, MemoryBlob.id == NoteTitleIndexPointer.blob_id)
        .where(
            Note.org_id == note.org_id,
            Note.id != note.id,
            effective_note_clause(),
            _not_cited(Note.id, note.title, text),
        ),
        dist,
        embedded,
    )
    stmt = select(near.c.id, near.c.title, literal(None, String), near.c.dist)
    return await _told(session, stmt, near, person_floor=PERSON_MIN_SIMILARITY_NOTE)


def _distance(embedded: Embedded | None) -> ColumnElement[float] | None:
    if embedded is None or embedded.vector is None:
        return None
    # ``<#>`` is the negated inner product, and on normalised vectors the
    # inner product is the cosine. It is the operator the index is built for.
    dist: ColumnElement[float] = MemoryBlob.embedding.max_inner_product(embedded.vector)
    return dist


def _not_cited(entity_id: Any, *texts: str | None) -> ColumnElement[bool]:
    """Not one the text names already: its author knows of it."""
    cited = sorted({code for t in texts if t for code in _CITED.findall(t)})
    code = func.left(cast(entity_id, String), 8)
    return code != all_(literal(cited, ARRAY(String)))


def _nearest(stmt: Select[Any], dist: ColumnElement[float], embedded: Embedded) -> Subquery:
    """The first :data:`LIMIT` of ``stmt`` by distance alone.

    Written so that the vector index can answer it: nothing but the distance
    in the order (a tie-break on the id makes the index unusable), and no
    table joined that the filters do not need (with the task's state in here
    the planner read every vector). On 46,420 tasks, 2026-12-25: 2 to 16 ms
    against 2 to 3 s."""
    return (
        stmt.where(
            MemoryBlob.embedding.is_not(None),
            # Vectors of two models are not comparable (ADR-0030).
            MemoryBlob.model_id == embedded.model_id,
        )
        .order_by(dist)
        .limit(LIMIT)
        .subquery("near")
    )


async def _told(
    session: AsyncSession, stmt: Select[Any], near: Subquery, *, person_floor: float
) -> list[Similar] | None:
    who = await caller.current(session)
    try:
        # In a savepoint: a comparison that fails must not take with it the
        # creation it is only a remark on.
        async with session.begin_nested():
            await session.execute(sa_text(_SETTINGS))
            rows = (await session.execute(stmt.order_by(near.c.dist, near.c.id))).all()
    except DBAPIError:
        logger.warning("similar items not compared: the query failed", exc_info=True)
        return None
    return [
        Similar(id=id_, title=title, state=state)
        for id_, title, state, d in rows
        if not who.is_person or -float(d) >= person_floor
    ]


__all__ = [
    "LIMIT",
    "PERSON_MIN_SIMILARITY_NOTE",
    "PERSON_MIN_SIMILARITY_TASK",
    "Similar",
    "to_note",
    "to_task",
]
