"""Reading the record of who moved a task (migration 0060, docs/adr/0102).

Every change of state, every possession taken and every handoff into a
checking station writes a row of ``task_moves`` (``models/task_move.py``).
The authors of a round are read from it inside the server; this module is
the read a caller outside it makes, so a reading of verification (how long
work waits in a checking station, where it goes from there) is a script over
REST or the CLI rather than a sequence of MCP calls rebuilt by hand
(task 80a7b696).

Workspace isolation is the row-level policy of the table; the explicit
``org_id`` predicate is the same boundary said where it is read.
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid
from dataclasses import dataclass

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from mycelium_core.models.membership import Role
from mycelium_core.models.task_move import TaskMove
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services.rbac import require_role


class MoveKind(enum.StrEnum):
    """What a row of ``task_moves`` records (the column's three values)."""

    move = "move"
    take = "take"
    handoff = "handoff"


@dataclass(frozen=True, slots=True)
class MoveRow:
    """One row, with the names its states had when it was read: a state
    renamed since reads under its new name, a deleted one as None."""

    move: TaskMove
    from_state: str | None
    into_state: str | None


async def list_moves(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID | None = None,
    since: dt.datetime | None = None,
    until: dt.datetime | None = None,
    from_state_id: uuid.UUID | None = None,
    into_state_id: uuid.UUID | None = None,
    kind: MoveKind | None = None,
    after: tuple[dt.datetime, uuid.UUID] | None = None,
    limit: int = 100,
) -> list[MoveRow]:
    """The moves of the workspace, oldest first, narrowed by task, window
    (``since`` inclusive, ``until`` exclusive), the state left or entered and
    the kind. Paged by the keyset ``(moved_at, id)``: ``after`` is the last
    row of the previous page. Fetches ``limit`` rows; the caller asks for one
    more to know whether a page follows."""
    await require_role(session, org_id, actor_id, Role.member)
    left = aliased(WorkflowState)
    entered = aliased(WorkflowState)
    stmt = (
        select(TaskMove, left.name, entered.name)
        .outerjoin(left, left.id == TaskMove.from_state_id)
        .outerjoin(entered, entered.id == TaskMove.into_state_id)
        .where(TaskMove.org_id == org_id)
    )
    if task_id is not None:
        stmt = stmt.where(TaskMove.task_id == task_id)
    if since is not None:
        stmt = stmt.where(TaskMove.moved_at >= since)
    if until is not None:
        stmt = stmt.where(TaskMove.moved_at < until)
    if from_state_id is not None:
        stmt = stmt.where(TaskMove.from_state_id == from_state_id)
    if into_state_id is not None:
        stmt = stmt.where(TaskMove.into_state_id == into_state_id)
    if kind is not None:
        stmt = stmt.where(TaskMove.kind == kind.value)
    if after is not None:
        at, last_id = after
        stmt = stmt.where(
            or_(TaskMove.moved_at > at, and_(TaskMove.moved_at == at, TaskMove.id > last_id))
        )
    stmt = stmt.order_by(TaskMove.moved_at.asc(), TaskMove.id.asc()).limit(limit)
    return [
        MoveRow(move=m, from_state=f, into_state=i)
        for m, f, i in (await session.execute(stmt)).all()
    ]


__all__ = ["MoveKind", "MoveRow", "list_moves"]
