"""The texts a memory has said (docs/adr/0123, task 5e0b8329).

A write that repeats a memory updates it instead of adding a second one, and
the new text takes the place of the old. :func:`replace_text` is the one way a
memory's text is replaced: it files the old text, with who wrote it, when and
from what, and signs the new one. :func:`versions` reads them back, so what a
memory said on a date can be told.

A replaced text is erased with its memory, with the person who wrote it (both
by foreign key), and with any source it was written under
(:func:`erase_of_sources`, called by the one erasure by provenance,
``memory.erase_citations``). Which of the sources a memory cites the replaced
text came from is not recorded, so the row names all of them and losing any one
erases it: a memory left standing with its other sources is worth keeping, a
text nobody recalls any more is not worth the doubt.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import literal
from sqlalchemy.types import Text

from mycelium_core.models.identity import Identity, IdentityKind
from mycelium_core.models.memory_blob import BlobSource, MemoryBlob, MemoryBlobRevision


@dataclass(frozen=True, slots=True)
class TextVersion:
    """One text of a memory. ``replaced_at`` None: the text it has now.
    ``written_by`` None: the writer is unknown, or gone."""

    text: str
    written_by: uuid.UUID | None
    author: str | None
    author_kind: str | None
    worker_id: uuid.UUID | None
    origin_model_id: str | None
    written_at: dt.datetime
    replaced_at: dt.datetime | None = None
    similarity: float | None = None


async def _signers(
    session: AsyncSession, ids: Sequence[uuid.UUID | None]
) -> dict[uuid.UUID, tuple[str, IdentityKind]]:
    known = {i for i in ids if i is not None}
    if not known:
        return {}
    rows = await session.execute(
        select(Identity.id, Identity.handle, Identity.kind).where(Identity.id.in_(known))
    )
    return {i: (handle, kind) for i, handle, kind in rows.all()}


def _signature(
    blob: MemoryBlob,
) -> tuple[uuid.UUID | None, uuid.UUID | None, str | None, dt.datetime]:
    """Who wrote the text the memory has now, in which working session, with
    which model, and when. A row no write signed (it is older than the
    signature, and no merge touched it) still has the text it was created
    with, so who began it wrote it."""
    if blob.text_written_at is None:
        return blob.created_by, None, blob.origin_model_id, blob.created_at
    return blob.text_written_by, blob.text_worker_id, blob.text_model_id, blob.text_written_at


async def current_worker(session: AsyncSession) -> uuid.UUID | None:
    """The working session the caller named, as the database stamps it on the
    activity log (``app.current_worker``, docs/adr/0115)."""
    raw = await session.scalar(sa_text("SELECT current_setting('app.current_worker', true)"))
    return uuid.UUID(raw) if raw else None


async def replace_text(
    session: AsyncSession,
    *,
    memory: MemoryBlob,
    text_body: str,
    written_by: uuid.UUID | None,
    origin_model_id: str | None,
    now: dt.datetime,
    similarity: float | None = None,
) -> TextVersion:
    """Put ``text_body`` in the place of the memory's text and return the text
    it replaced, filed. The caller holds the memory's row locked: a source
    erased between the read of its citations and this write would leave its
    words here."""
    author_id, worker_id, model_id, written_at = _signature(memory)
    signer = (await _signers(session, [author_id])).get(author_id) if author_id else None
    sources = (
        await session.execute(
            select(BlobSource.source_kind, BlobSource.source_id)
            .where(BlobSource.blob_id == memory.id)
            .distinct()
        )
    ).all()
    replaced = MemoryBlobRevision(
        org_id=memory.org_id,
        blob_id=memory.id,
        text=memory.text or "",
        written_by=author_id,
        person_id=author_id if signer is not None and signer[1] is IdentityKind.user else None,
        worker_id=worker_id,
        origin_model_id=model_id,
        written_at=written_at,
        replaced_at=now,
        similarity=None if similarity is None else Decimal(str(round(similarity, 4))),
        sources=sorted(_cited(kind, sid) for kind, sid in sources),
    )
    session.add(replaced)
    memory.text = text_body
    memory.text_written_by = written_by
    memory.text_worker_id = await current_worker(session)
    memory.text_model_id = origin_model_id
    memory.text_written_at = now
    await session.flush()
    return _version(replaced, signer)


def _version(row: MemoryBlobRevision, signer: tuple[str, IdentityKind] | None) -> TextVersion:
    return TextVersion(
        text=row.text,
        written_by=row.written_by,
        author=signer[0] if signer else None,
        author_kind=signer[1].value if signer else None,
        worker_id=row.worker_id,
        origin_model_id=row.origin_model_id,
        written_at=row.written_at,
        replaced_at=row.replaced_at,
        similarity=None if row.similarity is None else float(row.similarity),
    )


async def versions(
    session: AsyncSession, *, memory: MemoryBlob, at: dt.datetime | None = None
) -> list[TextVersion]:
    """The texts of the memory, the one it has now first; with ``at``, only
    the one it had then (none before it was written, nor where the text of
    that time was erased)."""
    rows = (
        (
            await session.execute(
                select(MemoryBlobRevision)
                .where(MemoryBlobRevision.blob_id == memory.id)
                .order_by(MemoryBlobRevision.replaced_at.desc(), MemoryBlobRevision.id)
            )
        )
        .scalars()
        .all()
    )
    author_id, worker_id, model_id, written_at = _signature(memory)
    signers = await _signers(session, [author_id, *(r.written_by for r in rows)])
    signer = signers.get(author_id) if author_id else None
    found = [
        TextVersion(
            text=memory.text or "",
            written_by=author_id,
            author=signer[0] if signer else None,
            author_kind=signer[1].value if signer else None,
            worker_id=worker_id,
            origin_model_id=model_id,
            written_at=written_at,
        ),
        *(_version(r, signers.get(r.written_by) if r.written_by else None) for r in rows),
    ]
    if at is None:
        return found
    return [
        v for v in found if v.written_at <= at and (v.replaced_at is None or at < v.replaced_at)
    ]


def _cited(kind: str, source_id: str) -> str:
    return f"{kind}:{source_id}"


async def erase_of_sources(session: AsyncSession, sources: Sequence[tuple[str, str]]) -> None:
    """Erase every replaced text written while its memory cited one of
    ``sources``."""
    cited = literal([_cited(kind, sid) for kind, sid in sources], ARRAY(Text))
    await session.execute(
        delete(MemoryBlobRevision).where(MemoryBlobRevision.sources.overlap(cited))
    )
