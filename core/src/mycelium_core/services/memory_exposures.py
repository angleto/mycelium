"""The register of the memories served and used (docs/adr/0135).

Whoever gives a memory to a reader calls :func:`served` with what it gave, in
the order it gave it, and not with what the search found: a page of a search,
or a context cut to its budget, gives fewer. It is written once the call has
committed, on the call's own connection and in a transaction of its own, so a
recall never fails, and never waits on a row, because of its register
(:func:`_write`). :func:`opened` is written the same way.

:func:`cited` is written with the text that names the memory, in its own
transaction: that one is a write already, and a citation is the sign of use
the register exists for.

A memory is a blob that indexes nothing (``memory.is_free_memory``). The
index of a task, a note or a comment is served by the same searches and left
out: its blobs are replaced at every edit of their source, and their rows with
them.

A row goes with its memory, by foreign key, and names the working session,
the task and the hold only as long as they exist: the session goes with the
person who opened it. :func:`prune` deletes what is older than
``memory_exposure_retention_days``.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import column, delete, func, literal, select, text, tuple_, values
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.types import Integer, Numeric, String

from mycelium_core.db import after_commit
from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.models.memory_exposure import (
    CitingKind,
    ExposureEvent,
    MemoryExposure,
    RecallSurface,
)
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.services import agent_workers
from mycelium_core.services.memory import is_free_memory

_log = logging.getLogger(__name__)
_UUID = PG_UUID(as_uuid=True)

#: Nothing is drawn at random: a recall gives a memory or it does not.
CERTAIN = Decimal(1)
#: The longest the write of the register may keep a call that has already
#: committed: on one lock, and on one statement.
_LOCK_TIMEOUT = "200ms"
_STATEMENT_TIMEOUT = "2s"


@dataclass(frozen=True, slots=True)
class _Noted:
    """What a call did with some memories, in the order it did."""

    org_id: uuid.UUID
    event: ExposureEvent
    blob_ids: tuple[uuid.UUID, ...]
    worker_id: uuid.UUID | None
    task_id: uuid.UUID | None = None
    surface: RecallSurface | None = None
    after: int = 0
    source_kind: CitingKind | None = None
    source_id: uuid.UUID | None = None


async def served(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    surface: RecallSurface,
    blob_ids: Iterable[uuid.UUID],
    task_id: uuid.UUID | None = None,
    after: int = 0,
) -> None:
    """Note that this call gives these memories. ``blob_ids`` is the whole
    answer in its order, the index of a task or a note included: it gets no
    row, and holds its place in the ranks. ``after`` is how many came before
    this page. A memory given twice is one row, at its first place.
    ``task_id`` is the task the recall was for; without one it is the task the
    session holds, when it holds exactly one."""
    given = tuple(dict.fromkeys(blob_ids))
    if given:
        worker = await agent_workers.session_worker(session)
        _write_later(
            session,
            _Noted(
                org_id,
                ExposureEvent.served,
                given,
                worker,
                task_id=task_id,
                surface=surface,
                after=after,
            ),
        )


async def opened(session: AsyncSession, *, org_id: uuid.UUID, blob_id: uuid.UUID) -> None:
    """Note that this call asked for one memory by its id."""
    worker = await agent_workers.session_worker(session)
    _write_later(session, _Noted(org_id, ExposureEvent.opened, (blob_id,), worker))


async def cited(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    source_kind: CitingKind,
    source_id: uuid.UUID,
    blob_ids: Iterable[uuid.UUID],
    task_id: uuid.UUID | None = None,
) -> None:
    """Record that a text names these memories, once for each: a text saved
    again, or edited around the citation, is not a second use."""
    named = tuple(dict.fromkeys(blob_ids))
    if named:
        worker = await agent_workers.session_worker(session)
        noted = _Noted(
            org_id,
            ExposureEvent.cited,
            named,
            worker,
            task_id=task_id,
            source_kind=source_kind,
            source_id=source_id,
        )
        await _write(session, noted)


def _write_later(session: AsyncSession, noted: _Noted) -> None:
    async def write(conn: AsyncConnection) -> None:
        # Whatever refuses it, the call has committed and its answer stands.
        try:
            async with conn.begin():
                await conn.execute(
                    select(
                        func.set_config("app.current_org", str(noted.org_id), True),
                        func.set_config("lock_timeout", _LOCK_TIMEOUT, True),
                        func.set_config("statement_timeout", _STATEMENT_TIMEOUT, True),
                    )
                )
                await _write(conn, noted)
        except (SQLAlchemyError, OSError) as exc:
            _log.warning("%d memories %s: not noted (%r)", len(noted.blob_ids), noted.event, exc)

    after_commit(session, write)


async def _write(conn: AsyncConnection | AsyncSession, noted: _Noted) -> None:
    lease_id, task_id = await _hold(conn, worker_id=noted.worker_id, task_id=noted.task_id)
    given = values(column("blob_id", _UUID), column("rank", Integer), name="given").data(
        [(blob_id, rank) for rank, blob_id in enumerate(noted.blob_ids, start=noted.after + 1)]
    )
    is_served = noted.event is ExposureEvent.served
    row = {
        # Of the database: the model's own default is one value for the statement.
        "id": func.gen_random_uuid(),
        "org_id": MemoryBlob.org_id,
        "blob_id": MemoryBlob.id,
        "event": literal(noted.event.value, String),
        "call_id": literal(uuid.uuid4() if is_served else None, _UUID),
        "rank": given.c.rank if is_served else literal(None, Integer),
        "surface": literal(noted.surface.value if noted.surface else None, String),
        "probability": literal(CERTAIN if is_served else None, Numeric(7, 6)),
        "source_kind": literal(noted.source_kind.value if noted.source_kind else None, String),
        "source_id": literal(noted.source_id, _UUID),
        "worker_id": literal(noted.worker_id, _UUID),
        "task_id": literal(task_id, _UUID),
        "lease_id": literal(lease_id, _UUID),
    }
    found = (
        select(*row.values())
        .select_from(given)
        .join(MemoryBlob, MemoryBlob.id == given.c.blob_id)
        .where(MemoryBlob.org_id == noted.org_id, is_free_memory())
        # One another transaction is erasing is left out, not waited for.
        .with_for_update(read=True, key_share=True, skip_locked=True, of=MemoryBlob)
    )
    await conn.execute(
        insert(MemoryExposure)
        .from_select(list(row), found)
        .on_conflict_do_nothing(
            index_elements=["blob_id", "source_kind", "source_id"],
            index_where=text("event = 'cited'"),
        )
    )


async def _hold(
    conn: AsyncConnection | AsyncSession, *, worker_id: uuid.UUID | None, task_id: uuid.UUID | None
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """The hold a session has on the task its call was for, and that task.
    Asked with no task, the one it holds: a session with two is not guessed."""
    if worker_id is None:
        return None, task_id
    held = select(TaskLease.id, TaskLease.task_id).where(
        TaskLease.holder_worker_id == worker_id,
        TaskLease.released_at.is_(None),
        TaskLease.expires_at > func.now(),
    )
    if task_id is not None:
        held = held.where(TaskLease.task_id == task_id)
    rows = (await conn.execute(held.limit(2))).all()
    if len(rows) != 1:
        return None, task_id
    return rows[0].id, rows[0].task_id


async def page(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    event: ExposureEvent | None = None,
    blob_id: uuid.UUID | None = None,
    after: tuple[dt.datetime, uuid.UUID] | None = None,
    limit: int,
) -> Sequence[MemoryExposure]:
    """The register from the oldest row, which is the order a reader that
    keeps up with it wants."""
    asked = select(MemoryExposure).where(MemoryExposure.org_id == org_id)
    if event is not None:
        asked = asked.where(MemoryExposure.event == event.value)
    if blob_id is not None:
        asked = asked.where(MemoryExposure.blob_id == blob_id)
    if after is not None:
        asked = asked.where(tuple_(MemoryExposure.at, MemoryExposure.id) > after)
    asked = asked.order_by(MemoryExposure.at, MemoryExposure.id).limit(limit)
    return (await session.execute(asked)).scalars().all()


async def prune(session: AsyncSession, *, before: dt.datetime) -> int:
    """Delete the rows older than ``before`` in the current workspace."""
    gone = await session.execute(delete(MemoryExposure).where(MemoryExposure.at < before))
    return int(getattr(gone, "rowcount", 0) or 0)
