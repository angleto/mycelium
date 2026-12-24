"""Attacks on the title index (task c0fe1545): each states what a reader expects."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import select, update

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import EmbedResult, EmbedSide, set_embedder_override
from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.models.note import NoteKind
from mycelium_core.models.note_part_index_pointer import NotePartIndexPointer
from mycelium_core.services import note_parts, note_search, task_search
from mycelium_core.services import notes as nt
from mycelium_core.services.auth import signup


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s, email=f"{uuid.uuid4().hex[:10]}@example.test", password="pw-strong-123", org_name="T"
        )
    return r.org_id, r.user_id


async def _texts(org: uuid.UUID, user: uuid.UUID, nid: uuid.UUID) -> list[str]:
    async with tenant_session(str(org), str(user)) as s:
        return [
            t or ""
            for t in (
                await s.execute(
                    select(MemoryBlob.text)
                    .join(NotePartIndexPointer, NotePartIndexPointer.blob_id == MemoryBlob.id)
                    .where(NotePartIndexPointer.note_id == nid)
                )
            ).scalars()
        ]


async def _exact(org: uuid.UUID, user: uuid.UUID, query: str) -> dict[uuid.UUID, dict[str, float]]:
    async with tenant_session(str(org), str(user)) as s:
        hits = await task_search.search_unified(
            s,
            org_id=org,
            actor_id=user,
            project_id=None,
            query=query,
            kinds=["note"],
            tag_ids=[],
            channel_keys=[],
            limit=10,
            include_archived=False,
            include_deleted=False,
            operation_id=uuid.uuid4().hex,
        )
    return {h.note_id: dict(h.scores_by_stage) for h in hits}


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("Plan", "Planimetry of the ground floor, measured twice"),
        ("Art", "Artisans of the valley and their workshops"),
        ("log", "Catalogue of the shelves in the archive"),
        ("Release 2.6", "Release 2.6.16 went out on Tuesday"),
        ("Sprint 1", "Sprint 12 closes the quarter"),
    ],
)
async def test_a_title_that_is_the_start_of_another_word_is_indexed(title: str, body: str) -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        note = await nt.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, title=title, text=body
        )
        nid = note.id
    stages = (await _exact(org, user, title)).get(nid, {})
    assert any(k.startswith("lexical") for k in stages), (stages, await _texts(org, user, nid))


class _Gated(FakeEmbedder):
    """Holds the embed of a text that contains ``needle`` until released."""

    needle = ""
    entered: asyncio.Event
    release: asyncio.Event

    async def embed(self, text: str, *, side: EmbedSide) -> EmbedResult:
        cls = type(self)
        if cls.needle and cls.needle in text and not cls.entered.is_set():
            cls.entered.set()
            await asyncio.wait_for(cls.release.wait(), 60)
        return await super().embed(text, side=side)


async def _race(first: str, monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], str]:
    monkeypatch.setattr(note_search, "_EMBED_TIMEOUT_S", 90.0)
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        nid = (
            await nt.create_note(
                s, org_id=org, actor_id=user, kind=NoteKind.text, title="Oldname", text="oldbody"
            )
        ).id
    async with tenant_session(str(org), str(user)) as s:
        part = (await note_parts.list_parts(s, org_id=org, note_id=nid))[0]
        pid, pv = part.id, part.version
        nv = (await nt.get_note(s, org_id=org, note_id=nid)).version
    _Gated.entered, _Gated.release = asyncio.Event(), asyncio.Event()
    set_embedder_override(_Gated)

    async def rename() -> None:
        async with tenant_session(str(org), str(user)) as s:
            await nt.update_note(
                s, org_id=org, actor_id=user, note_id=nid, expected_version=nv, title="Newname"
            )

    async def edit() -> None:
        async with tenant_session(str(org), str(user)) as s:
            await note_parts.update_part(
                s, org_id=org, actor_id=user, part_id=pid, expected_version=pv, body="newbody"
            )

    slow, fast = (rename, edit) if first == "rename" else (edit, rename)
    _Gated.needle = "Newname" if first == "rename" else "newbody"
    t = asyncio.create_task(slow())
    await asyncio.wait_for(_Gated.entered.wait(), 60)
    f = asyncio.create_task(fast())
    await asyncio.wait({f}, timeout=10)
    order = "fast committed during the slow embed" if f.done() else "fast waited for the slow one"
    _Gated.release.set()
    await asyncio.gather(t, f)
    set_embedder_override(FakeEmbedder)
    # What the periodic sweeps repair, they may.
    async with tenant_session(str(org), str(user)) as s:
        await note_search.run_pointer_backfill(s)
    async with tenant_session(str(org), str(user)) as s:
        if hasattr(note_search, "run_title_backfill"):  # absent on 062028bc
            await note_search.run_title_backfill(s)
    return await _texts(org, user, nid), order


@pytest.mark.parametrize("first", ["rename", "edit"])
async def test_a_rename_and_an_edit_at_once_both_reach_the_index(
    first: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts, order = await _race(first, monkeypatch)
    # The title is asked of the index only where it is indexed (not on 062028bc).
    assert len(texts) == 1 and texts[0].endswith("newbody"), (order, texts)


async def test_the_title_sweep_does_not_undo_an_edit_made_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(note_search, "_EMBED_TIMEOUT_S", 90.0)
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        nid = (
            await nt.create_note(
                s, org_id=org, actor_id=user, kind=NoteKind.text, title="Heron", text="oldbody"
            )
        ).id
    async with tenant_session(str(org), str(user)) as s:
        part = (await note_parts.list_parts(s, org_id=org, note_id=nid))[0]
        pid, pv = part.id, part.version
        ptr = (
            await s.execute(select(NotePartIndexPointer).where(NotePartIndexPointer.part_id == pid))
        ).scalar_one()
        ptr.content_hash = note_search.content_hash("oldbody")
        await s.execute(
            update(MemoryBlob).where(MemoryBlob.id == ptr.blob_id).values(text="oldbody")
        )
    _Gated.entered, _Gated.release = asyncio.Event(), asyncio.Event()
    _Gated.needle = "oldbody"
    set_embedder_override(_Gated)

    async def sweep() -> None:
        async with tenant_session(str(org), str(user), actor_kind="system") as s:
            await note_search.run_title_backfill(s, batch_size=1)

    async def edit() -> None:
        async with tenant_session(str(org), str(user)) as s:
            await note_parts.update_part(
                s, org_id=org, actor_id=user, part_id=pid, expected_version=pv, body="newbody"
            )

    t = asyncio.create_task(sweep())
    await asyncio.wait_for(_Gated.entered.wait(), 60)
    await asyncio.wait_for(edit(), 60)
    _Gated.release.set()
    await t
    set_embedder_override(FakeEmbedder)
    async with tenant_session(str(org), str(user)) as s:
        await note_search.run_title_backfill(s)
    assert await _texts(org, user, nid) == ["Heron\n\nnewbody"]


async def test_the_sweep_ends_on_a_title_the_blob_cannot_show() -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        for t in ("Tab ending\t", "\nLine first", "Nbsp end\u00a0"):
            await nt.create_note(
                s, org_id=org, actor_id=user, kind=NoteKind.text, title=t, text="body"
            )
    counts = []
    for _ in range(2):
        async with tenant_session(str(org), str(user)) as s:
            counts.append((await note_search.run_title_backfill(s)).indexed)
    assert counts == [0, 0]


async def test_a_scoped_out_note_never_shows_its_title_after_a_rename() -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        nid = (
            await nt.create_note(
                s,
                org_id=org,
                actor_id=user,
                kind=NoteKind.text,
                title="Secretive",
                text="b",
                index_scope="none",
            )
        ).id
        nv = (await nt.get_note(s, org_id=org, note_id=nid)).version
    async with tenant_session(str(org), str(user)) as s:
        await nt.update_note(
            s, org_id=org, actor_id=user, note_id=nid, expected_version=nv, title="Secretive two"
        )
    async with tenant_session(str(org), str(user)) as s:
        await note_search.run_title_backfill(s)
    assert await _texts(org, user, nid) == []


async def test_the_sweep_does_not_count_a_first_line_the_chunker_joined() -> None:
    """A paragraph longer than a chunk loses its line breaks, so its blob does
    not show the title as a line: looked at again, never written again."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        await nt.create_note(
            s,
            org_id=org,
            actor_id=user,
            kind=NoteKind.text,
            title="Heron",
            text="Heron\n" + "word " * 1000,
        )
    async with tenant_session(str(org), str(user)) as s:
        sweep = await note_search.run_title_backfill(s)
    assert sweep.indexed == 0 and sweep.last_examined is not None


async def test_a_part_put_in_front_during_a_rename_takes_the_new_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rename listed the parts before this one was committed, and the part
    read the title before the rename was: neither knew of the other. Observed
    failing without the parts being listed again under the note's lock."""
    monkeypatch.setattr(note_search, "_EMBED_TIMEOUT_S", 90.0)
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        note = await nt.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, title="Oldname", text="one"
        )
        nid, nv = note.id, note.version
    _Gated.entered, _Gated.release = asyncio.Event(), asyncio.Event()
    _Gated.needle = "Newname"
    set_embedder_override(_Gated)

    async def rename() -> None:
        async with tenant_session(str(org), str(user)) as s:
            await nt.update_note(
                s, org_id=org, actor_id=user, note_id=nid, expected_version=nv, title="Newname"
            )

    t = asyncio.create_task(rename())
    await asyncio.wait_for(_Gated.entered.wait(), 60)
    async with tenant_session(str(org), str(user)) as s:
        await note_parts.create_part(s, org_id=org, actor_id=user, note_id=nid, body="zero", ord=0)
    _Gated.release.set()
    await t
    assert sorted(await _texts(org, user, nid)) == ["Newname\n\nzero", "one"]
