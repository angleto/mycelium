"""The locks on the rows of blobs: who writes more than one takes them all at
once, in id order (ADR-0114, docs/adr/0133).

Its own module because ``task_search`` and ``note_search`` reach ``memory``
only through a call-time import; this one imports models alone.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from sqlalchemy import CompoundSelect, Select, any_, func, literal, or_, select
from sqlalchemy.dialects.postgresql import ARRAY, TEXT
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.models.memory_blob import BlobSource, MemoryBlob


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
    await _hold(session, blob_ids, key_share=False)


async def hold_blobs(session: AsyncSession, blob_ids: Iterable[uuid.UUID]) -> None:
    """Take the row of each of these blobs before writing the first, FOR NO
    KEY UPDATE: a row that only names a blob goes on being written."""
    ids = func.unnest(literal(sorted(blob_ids, key=str), ARRAY(PG_UUID(as_uuid=True))))
    await _hold(session, select(ids), key_share=True)


async def hold_blobs_of_sources(
    session: AsyncSession, sources: Iterable[tuple[str, str]], *, outright: bool = False
) -> None:
    """:func:`hold_blobs` for every blob that cites one of ``sources``;
    ``outright`` FOR UPDATE, before a delete.

    A note's title and its text are two blobs, written up to 2 s of embedding
    apart, and whoever wants both must not come between."""
    by_kind: dict[str, set[str]] = {}
    for kind, source_id in sources:
        by_kind.setdefault(kind, set()).add(source_id)
    if not by_kind:
        return
    cites = [
        (BlobSource.source_kind == kind)
        & (BlobSource.source_id == any_(literal(sorted(ids), ARRAY(TEXT))))
        for kind, ids in sorted(by_kind.items())
    ]
    await _hold(session, select(BlobSource.blob_id).where(or_(*cites)), key_share=not outright)


async def _hold(
    session: AsyncSession,
    blob_ids: Select[tuple[uuid.UUID]] | CompoundSelect[tuple[uuid.UUID]],
    *,
    key_share: bool,
) -> None:
    await session.execute(
        select(MemoryBlob.id)
        .where(MemoryBlob.id.in_(blob_ids))
        .order_by(MemoryBlob.id)
        .with_for_update(key_share=key_share)
    )
