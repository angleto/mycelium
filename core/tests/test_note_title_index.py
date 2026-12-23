"""A note is found by its title (task c0fe1545).

The title of a note is indexed with the note's first part. Each test writes in
one transaction and reads in the next, because the index flushes at commit.
All of them but the one about a body that opens with the title were observed
failing on 062028bc, where no blob carried a note's title.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.models.note import NoteKind
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.note_part_index_pointer import NotePartIndexPointer
from mycelium_core.services import note_parts, note_search, task_search, taxonomy
from mycelium_core.services import notes as nt
from mycelium_core.services.auth import signup

_TITLE = "Heron migration calendar"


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


async def _note(
    s: AsyncSession,
    org: uuid.UUID,
    user: uuid.UUID,
    title: str | None,
    *bodies: str,
    project_id: uuid.UUID | None = None,
) -> uuid.UUID:
    note = await nt.create_note(
        s,
        org_id=org,
        actor_id=user,
        kind=NoteKind.text,
        title=title,
        text=bodies[0],
        project_id=project_id,
    )
    for body in bodies[1:]:
        await note_parts.create_part(s, org_id=org, actor_id=user, note_id=note.id, body=body)
    return note.id


async def _indexed(s: AsyncSession, note_id: uuid.UUID) -> list[str]:
    """The first chunk of every part of the note, in the parts' order."""
    rows = await s.execute(
        select(MemoryBlob.text)
        .join(NotePartIndexPointer, NotePartIndexPointer.blob_id == MemoryBlob.id)
        .join(NotePart, NotePart.id == NotePartIndexPointer.part_id)
        .where(NotePartIndexPointer.note_id == note_id, NotePartIndexPointer.chunk_index == 0)
        .order_by(NotePart.ord)
    )
    return [t or "" for t in rows.scalars()]


async def _version(s: AsyncSession, org: uuid.UUID, note_id: uuid.UUID) -> int:
    return (await nt.get_note(s, org_id=org, note_id=note_id)).version


async def test_a_note_is_found_by_its_title_before_notes_that_mention_the_words() -> None:
    """In passing, that is: a note that quotes the title word for word has the
    same word score as the note that bears it, and the vectors decide."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        wanted = await _note(s, org, user, _TITLE, "dates and wetlands, one row per week")
        for i in range(3):
            await _note(
                s,
                org,
                user,
                f"Minutes {i}",
                f"item {i}: the calendar of the office moves, the heron survey is late and "
                "the migration of the old archive waits for the budget",
            )
    async with tenant_session(str(org), str(user)) as s:
        hits = await task_search.search_unified(
            s,
            org_id=org,
            actor_id=user,
            project_id=None,
            query=_TITLE,
            kinds=["note"],
            tag_ids=[],
            channel_keys=[],
            limit=3,
            include_archived=False,
            include_deleted=False,
            operation_id=uuid.uuid4().hex,
        )
    assert hits[0].note_id == wanted


async def test_only_the_first_part_carries_the_title() -> None:
    """On every part, one title would fill a list that is not grouped by note."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        nid = await _note(s, org, user, _TITLE, "one", "two", "three")
    async with tenant_session(str(org), str(user)) as s:
        assert await _indexed(s, nid) == [f"{_TITLE}\n\none", "two", "three"]


async def test_a_body_that_opens_with_the_title_does_not_say_it_twice() -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        nid = await _note(s, org, user, _TITLE, f"# {_TITLE}\n\nbody")
    async with tenant_session(str(org), str(user)) as s:
        assert await _indexed(s, nid) == [f"# {_TITLE}\n\nbody"]


async def test_a_rename_reaches_the_index() -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        nid = await _note(s, org, user, _TITLE, "one", "two")
    async with tenant_session(str(org), str(user)) as s:
        await nt.update_note(
            s,
            org_id=org,
            actor_id=user,
            note_id=nid,
            expected_version=await _version(s, org, nid),
            title="Stork ledger",
        )
    async with tenant_session(str(org), str(user)) as s:
        assert await _indexed(s, nid) == ["Stork ledger\n\none", "two"]


@pytest.mark.parametrize("change", ["reorder", "insert_in_front", "trash", "restore", "delete"])
async def test_the_title_follows_the_first_part(change: str) -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        nid = await _note(s, org, user, _TITLE, "one", "two")
    async with tenant_session(str(org), str(user)) as s:
        first, second = [p.id for p in await note_parts.list_parts(s, org_id=org, note_id=nid)]
        who = {"org_id": org, "actor_id": user}
        if change == "reorder":
            await note_parts.reorder_parts(s, **who, note_id=nid, part_ids=[second, first])
        elif change == "insert_in_front":
            await note_parts.create_part(s, **who, note_id=nid, body="zero", ord=0)
        elif change == "delete":
            await note_parts.delete_part(s, **who, part_id=first)
        else:
            await note_parts.trash_part(s, **who, part_id=first)
    if change == "restore":
        async with tenant_session(str(org), str(user)) as s:
            await note_parts.restore_part(s, org_id=org, actor_id=user, part_id=first)
    expected = {
        "reorder": [f"{_TITLE}\n\ntwo", "one"],
        "insert_in_front": [f"{_TITLE}\n\nzero", "one", "two"],
        "trash": [f"{_TITLE}\n\ntwo"],
        "delete": [f"{_TITLE}\n\ntwo"],
        "restore": [f"{_TITLE}\n\none", "two"],
    }[change]
    async with tenant_session(str(org), str(user)) as s:
        assert await _indexed(s, nid) == expected


async def test_a_merged_part_leaves_its_old_title_and_project_behind() -> None:
    """The moved part changes text (it loses the title) and note at once: its
    blob takes the target's project, which the database refuses beside the old
    project's tag."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        a = (await taxonomy.create_project(s, org_id=org, actor_id=user, name="A")).id
        b = (await taxonomy.create_project(s, org_id=org, actor_id=user, name="B")).id
        target = await _note(s, org, user, "Target", "kept", project_id=a)
        source = await _note(s, org, user, _TITLE, "moved", project_id=b)
    async with tenant_session(str(org), str(user)) as s:
        await note_parts.merge_notes(
            s, org_id=org, actor_id=user, target_note_id=target, source_note_id=source
        )
    async with tenant_session(str(org), str(user)) as s:
        assert await _indexed(s, target) == ["Target\n\nkept", "moved"]
        projects = (
            await s.execute(
                select(MemoryBlob.project_id)
                .join(NotePartIndexPointer, NotePartIndexPointer.blob_id == MemoryBlob.id)
                .where(NotePartIndexPointer.note_id == target)
            )
        ).scalars()
        assert set(projects) == {a}


async def test_the_sweep_gives_the_title_to_notes_indexed_without_it_once() -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        nid = await _note(s, org, user, _TITLE, "one", "two")
        await _note(s, org, user, None, "untitled")
    async with tenant_session(str(org), str(user)) as s:
        # The state the previous indexer left: the text and hash of the body alone.
        pointer = (
            await s.execute(
                select(NotePartIndexPointer)
                .join(MemoryBlob, MemoryBlob.id == NotePartIndexPointer.blob_id)
                .where(MemoryBlob.text.startswith(_TITLE))
            )
        ).scalar_one()
        pointer.content_hash = note_search.content_hash("one")
        await s.execute(
            update(MemoryBlob).where(MemoryBlob.id == pointer.blob_id).values(text="one")
        )
    async with tenant_session(str(org), str(user)) as s:
        assert (await note_search.run_title_backfill(s)).indexed == 1
    async with tenant_session(str(org), str(user)) as s:
        assert await _indexed(s, nid) == [f"{_TITLE}\n\none", "two"]
        assert await note_search.run_title_backfill(s) == (0, None)
