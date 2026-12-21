"""The lock every writer of a blob's project takes (ADR-0114, migration 0081).

Its own module because the three callers are ``memory``, ``task_search`` and
``note_search``, and the last two reach ``memory`` only through a call-time
import; this one imports models alone.
"""

from __future__ import annotations

import uuid

from sqlalchemy import CompoundSelect, Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.models.memory_blob import MemoryBlob


async def lock_blobs_for_tagging(
    session: AsyncSession, blob_ids: Select[tuple[uuid.UUID]] | CompoundSelect[tuple[uuid.UUID]]
) -> None:
    """Take the row lock of every blob in ``blob_ids``, in id order.

    Every writer of a blob's project, its tags or its scalar, takes it
    before it reads what is there (``attach_blob_tag``, the task and note
    syncs). Two of them on one blob then run one after the other, and the
    second reads what the first committed: a hand tag written while a note
    moves is seen and removed by the move, or sees the move and is refused
    with a readable error, instead of both passing on what neither could
    see. The database refuses the contradiction either way (migration
    0081); the lock is what makes the outcome the right one rather than a
    refusal of whichever commits second. Id order, so two bulk syncs over
    overlapping blobs cannot deadlock.
    """
    await session.execute(
        select(MemoryBlob.id)
        .where(MemoryBlob.id.in_(blob_ids))
        .order_by(MemoryBlob.id)
        .with_for_update()
    )
