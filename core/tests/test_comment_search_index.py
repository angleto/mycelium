"""The comment index's maintenance paths (task 5b1d64f0, docs/adr/0120).

What ``api/tests/test_search_comments.py`` cannot reach through the search:
the back-catalogue backfill, a rewrite inside one session across a
checkpoint, and the hard deletes that remove a comment by cascade and must
take its blobs with it (an orphan would surface as an opaque blob row
quoting the comment).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import delete, func, select

from mycelium_core.db import admin_session, tenant_checkpoint, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.models.comment_index_pointer import CommentIndexPointer
from mycelium_core.models.memory_blob import BlobSource, MemoryBlob
from mycelium_core.models.note import NoteKind
from mycelium_core.models.note_part import NotePart
from mycelium_core.services import annotations as anno
from mycelium_core.services import comment_search, trash
from mycelium_core.services import note_parts as np
from mycelium_core.services import notes as nt
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import signup


@pytest.fixture
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="CS",
        )
    return r.org_id, r.user_id


async def _blobs_of(s, comment_id: uuid.UUID) -> list[uuid.UUID]:  # type: ignore[no-untyped-def]
    """The comment's blobs by provenance, which outlives the comment row."""
    return list(
        (
            await s.execute(
                select(BlobSource.blob_id).where(
                    BlobSource.source_kind == comment_search.SOURCE_KIND,
                    BlobSource.source_id == str(comment_id),
                )
            )
        )
        .scalars()
        .all()
    )


async def _task_comment(org: uuid.UUID, owner: uuid.UUID, body: str) -> tuple[uuid.UUID, uuid.UUID]:
    async with tenant_session(str(org), str(owner)) as s:
        t = await tasks_svc.create_task(s, org_id=org, actor_id=owner, title="diary")
        c = await anno.create_comment(
            s, org_id=org, actor_id=owner, doc_kind="task_description", doc_id=t.id, body=body
        )
        return t.id, c.id


async def test_the_backfill_indexes_a_comment_written_before_the_index(_embedder: None) -> None:
    org, owner = await _org()
    _tid, cid = await _task_comment(org, owner, "scritto prima dell'indice")
    async with tenant_session(str(org), str(owner)) as s:
        # What a comment written before migration 0092 looks like: no
        # pointer, no blob.
        blobs = await _blobs_of(s, cid)
        assert blobs
        await s.execute(delete(MemoryBlob).where(MemoryBlob.id.in_(blobs)))
    async with tenant_session(str(org), str(owner)) as s:
        assert await _blobs_of(s, cid) == []
        cursor = None
        while True:
            sweep = await comment_search.run_backfill(s, after=cursor)
            if sweep.last is None:
                break
            cursor = sweep.last
    async with tenant_session(str(org), str(owner)) as s:
        assert await _blobs_of(s, cid)
        n = (
            await s.execute(
                select(func.count())
                .select_from(CommentIndexPointer)
                .where(CommentIndexPointer.comment_id == cid)
            )
        ).scalar_one()
        assert n >= 1


async def test_a_comment_rewritten_twice_in_one_session(_embedder: None) -> None:
    """Written, checkpointed, edited and committed in one session: the second
    rewrite adds pointers under the keys the first wrote."""
    org, owner = await _org()
    async with tenant_session(str(org), str(owner)) as s:
        t = await tasks_svc.create_task(s, org_id=org, actor_id=owner, title="diary")
        c = await anno.create_comment(
            s, org_id=org, actor_id=owner, doc_kind="task_description", doc_id=t.id, body="uno"
        )
        await tenant_checkpoint(s)
        await anno.edit(
            s,
            org_id=org,
            actor_id=owner,
            annotation_id=c.id,
            body="due",
            expected_version=c.version,
        )
        cid = c.id
    async with tenant_session(str(org), str(owner)) as s:
        texts = (
            (
                await s.execute(
                    select(MemoryBlob.text).where(MemoryBlob.id.in_(await _blobs_of(s, cid)))
                )
            )
            .scalars()
            .all()
        )
        assert list(texts) == ["due"]


async def test_emptying_the_bin_erases_the_comments_of_a_purged_task(_embedder: None) -> None:
    org, owner = await _org()
    tid, cid = await _task_comment(org, owner, "nel cestino")
    async with tenant_session(str(org), str(owner)) as s:
        t = await tasks_svc.get_task(s, org_id=org, task_id=tid)
        await tasks_svc.soft_delete_task(
            s, org_id=org, actor_id=owner, task_id=tid, expected_version=t.version
        )
    async with tenant_session(str(org), str(owner)) as s:
        assert await _blobs_of(s, cid)
        await trash.empty_trash(s, org_id=org, actor_id=owner)
    async with tenant_session(str(org), str(owner)) as s:
        assert await _blobs_of(s, cid) == []


async def test_deleting_a_part_erases_its_annotations(_embedder: None) -> None:
    org, owner = await _org()
    async with tenant_session(str(org), str(owner)) as s:
        note = await nt.create_note(
            s, org_id=org, actor_id=owner, kind=NoteKind.text, title="N", text="primo"
        )
        second = await np.create_part(s, org_id=org, actor_id=owner, note_id=note.id, body="altro")
        c = await anno.create_comment(
            s, org_id=org, actor_id=owner, doc_kind="note_part", doc_id=second.id, body="nota"
        )
        cid, pid = c.id, second.id
    async with tenant_session(str(org), str(owner)) as s:
        assert await _blobs_of(s, cid)
        await np.delete_part(s, org_id=org, actor_id=owner, part_id=pid)
    async with tenant_session(str(org), str(owner)) as s:
        assert (await s.execute(select(NotePart.id).where(NotePart.id == pid))).first() is None
        assert await _blobs_of(s, cid) == []


async def test_mcp_search_names_the_comment_that_found_the_task(_embedder: None) -> None:
    """The MCP ``search`` with its default kinds: the task's row, with the
    comment that gave it, and no opaque blob row for the comment."""
    from decimal import Decimal

    from tests_helpers import stdio_agent

    from mycelium_core.services import billing
    from mycelium_mcp.server import search

    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="CS-mcp",
        )
    assert r.token is not None
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        await billing.grant_credits(s, org_id=r.org_id, actor_id=r.user_id, amount=Decimal(100))
        await billing.upsert_rate_card(
            s,
            org_id=r.org_id,
            actor_id=r.user_id,
            model_id=FakeEmbedder.model_id,
            provider="local",
            values={"credits_per_input": Decimal("0.001")},
        )
    await stdio_agent(r.token, r.org_id)
    tid, cid = await _task_comment(r.org_id, r.user_id, "il fornitore conferma vulpendrax")

    out = await search(token=r.token, org_id=str(r.org_id), query="vulpendrax")
    rows = [h for h in out["hits"] if h.get("task_id") == str(tid)]
    assert len(rows) == 1, out
    assert rows[0]["comment_id"] == str(cid), out
    assert not any(h["kind"] == "blob" for h in out["hits"]), out
