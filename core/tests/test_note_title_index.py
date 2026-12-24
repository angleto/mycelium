"""A note is found by its title, which is its own source in the search index
(task c0fe1545, docs/adr/0133).

Each test writes in one transaction and reads in the next, because the index
flushes at commit. The concurrent ones hold two calls the API makes at the point
where each would reach the other's rows: neither may fail, because a deadlock is
answered to the caller as an error and its write is lost.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import EmbedResult, EmbedSide, set_embedder_override
from mycelium_core.models.memory_blob import BlobSource, MemoryBlob, MemoryBlobTag
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.note_part_index_pointer import NotePartIndexPointer
from mycelium_core.models.note_title_index_pointer import NoteTitleIndexPointer
from mycelium_core.models.tag import TagKind
from mycelium_core.services import (
    entity_revisions,
    memory,
    note_erasure,
    note_parts,
    note_search,
    note_title_search,
    task_search,
    taxonomy,
    trash,
)
from mycelium_core.services import notes as nt
from mycelium_core.services.auth import signup

_TITLE = "Heron migration calendar"
Ids = tuple[uuid.UUID, uuid.UUID]


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _org() -> Ids:
    async with admin_session() as s:
        r = await signup(
            s, email=f"{uuid.uuid4().hex[:10]}@example.test", password="pw-strong-123", org_name="T"
        )
    return r.org_id, r.user_id


async def _note(
    s: AsyncSession,
    ids: Ids,
    title: str | None,
    *bodies: str,
    project_id: uuid.UUID | None = None,
) -> uuid.UUID:
    org, user = ids
    note = await nt.create_note(
        s,
        org_id=org,
        actor_id=user,
        kind=NoteKind.text,
        title=title,
        text=bodies[0] if bodies else None,
        project_id=project_id,
    )
    for body in bodies[1:]:
        await note_parts.create_part(s, org_id=org, actor_id=user, note_id=note.id, body=body)
    return note.id


async def _version(s: AsyncSession, ids: Ids, note_id: uuid.UUID) -> int:
    return (await nt.get_note(s, org_id=ids[0], note_id=note_id)).version


async def _title(ids: Ids, note_id: uuid.UUID) -> tuple[str | None, uuid.UUID | None] | None:
    """The indexed title of the note and the project its blob is in."""
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        row = (
            await s.execute(
                select(MemoryBlob.text, MemoryBlob.project_id)
                .join(NoteTitleIndexPointer, NoteTitleIndexPointer.blob_id == MemoryBlob.id)
                .where(NoteTitleIndexPointer.note_id == note_id)
            )
        ).one_or_none()
    return None if row is None else (row[0], row[1])


async def _parts(ids: Ids, note_id: uuid.UUID) -> list[str]:
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        rows = await s.execute(
            select(MemoryBlob.text)
            .join(NotePartIndexPointer, NotePartIndexPointer.blob_id == MemoryBlob.id)
            .where(NotePartIndexPointer.note_id == note_id)
        )
        return sorted(t or "" for t in rows.scalars())


async def _title_tags(ids: Ids, note_id: uuid.UUID) -> set[uuid.UUID]:
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        return set(
            (
                await s.execute(
                    select(MemoryBlobTag.tag_id)
                    .join(
                        NoteTitleIndexPointer,
                        NoteTitleIndexPointer.blob_id == MemoryBlobTag.blob_id,
                    )
                    .where(NoteTitleIndexPointer.note_id == note_id)
                )
            ).scalars()
        )


async def _title_blobs(ids: Ids) -> int:
    """The title blobs of the workspace, with or without a pointer."""
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        return (
            await s.execute(
                select(func.count())
                .select_from(BlobSource)
                .where(BlobSource.source_kind == note_title_search.SOURCE_KIND)
            )
        ).scalar_one()


async def _search(
    ids: Ids, query: str, *, kinds: tuple[str, ...] = ("note",), **over: object
) -> list[task_search.UnifiedHit]:
    args: dict[str, object] = {
        "project_id": None,
        "tag_ids": [],
        "limit": 10,
        "include_archived": False,
        "include_deleted": False,
        **over,
    }
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        return await task_search.search_unified(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            query=query,
            kinds=list(kinds),
            channel_keys=[],
            operation_id=uuid.uuid4().hex,
            **args,  # type: ignore[arg-type]
        )


# ---------------------------------------------------------------- what is found


async def test_a_note_is_found_by_its_title_before_notes_that_mention_the_words() -> None:
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        wanted = await _note(s, ids, _TITLE, "dates and wetlands, one row per week")
        for i in range(3):
            await _note(
                s,
                ids,
                f"Minutes {i}",
                f"item {i}: the calendar of the office moves, the heron survey is late and "
                "the migration of the old archive waits for the budget",
            )
    assert (await _search(ids, _TITLE, limit=3))[0].note_id == wanted


async def test_a_note_with_a_title_and_no_text_is_found() -> None:
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, _TITLE)
    [hit] = await _search(ids, _TITLE)
    assert (hit.note_id, hit.part_id, hit.title) == (nid, None, _TITLE)
    # And by its id, which goes through the same blob.
    assert [h.note_id for h in await _search(ids, str(nid)[:8])] == [nid]


async def test_a_note_found_by_title_and_text_is_one_row_that_opens_the_section() -> None:
    """The title is already on the row: the section that matched gives the
    snippet and the place to open, and neither comes back as an opaque blob."""
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, _TITLE, "nothing here", "the heron calendar of the migration")
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        parts = [p.id for p in await note_parts.list_parts(s, org_id=ids[0], note_id=nid)]
    hits = await _search(ids, _TITLE, kinds=("note", "blob"))
    assert [(h.kind, h.note_id) for h in hits] == [("note", nid)]
    assert hits[0].part_id in parts
    assert parts[1] in {hits[0].part_id, *hits[0].other_part_ids}


async def test_the_title_is_once_in_a_list_not_grouped_by_note() -> None:
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await _note(s, ids, _TITLE, "one", "two", "three", "four")
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        hits = await memory.retrieve(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            project_id=None,
            query=_TITLE,
            operation_id=uuid.uuid4().hex,
            limit=10,
        )
    assert [h.blob.text for h in hits].count(_TITLE) == 1


# ---------------------------------------------------------------- how it follows


async def test_a_rename_rewrites_the_title_and_no_part() -> None:
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, _TITLE, "one", "two")
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        blob = (await s.execute(select(NoteTitleIndexPointer.blob_id))).scalar_one()
        await nt.update_note(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            note_id=nid,
            expected_version=await _version(s, ids, nid),
            title="Stork ledger",
        )
    assert await _title(ids, nid) == ("Stork ledger", None)
    assert await _parts(ids, nid) == ["one", "two"]
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        assert (await s.execute(select(NoteTitleIndexPointer.blob_id))).scalar_one() == blob


async def test_the_title_moves_with_the_note() -> None:
    """Its scalar and its structural tags: a project's search finds the title
    where the note is and nowhere else."""
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        a = (await taxonomy.create_project(s, **who, name="A")).id
        b = (await taxonomy.create_project(s, **who, name="B")).id
        nid = await _note(s, ids, _TITLE, "one", project_id=a)
    assert await _title(ids, nid) == (_TITLE, a)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await nt.attach_tag(s, **who, note_id=nid, tag_id=b)
    assert await _title(ids, nid) == (_TITLE, b)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        tags = set(
            (
                await s.execute(
                    select(MemoryBlobTag.tag_id).join(
                        NoteTitleIndexPointer,
                        NoteTitleIndexPointer.blob_id == MemoryBlobTag.blob_id,
                    )
                )
            ).scalars()
        )
    assert b in tags and a not in tags
    assert await _search(ids, _TITLE, project_id=a) == []
    assert [h.note_id for h in await _search(ids, _TITLE, project_id=b)] == [nid]


async def test_a_merge_leaves_each_title_with_its_note() -> None:
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        a = (await taxonomy.create_project(s, **who, name="A")).id
        b = (await taxonomy.create_project(s, **who, name="B")).id
        target = await _note(s, ids, "Target", "kept", project_id=a)
        source = await _note(s, ids, _TITLE, "moved", project_id=b)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await note_parts.merge_notes(s, **who, target_note_id=target, source_note_id=source)
    assert await _title(ids, target) == ("Target", a)
    assert await _parts(ids, target) == ["kept", "moved"]
    # The source is in the bin, and its title with it.
    assert source not in {h.note_id for h in await _search(ids, _TITLE)}


async def test_the_title_is_withheld_and_comes_back_with_its_note() -> None:
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, _TITLE, "one")
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await nt.soft_delete_note(
            s, **who, note_id=nid, expected_version=await _version(s, ids, nid)
        )
    assert await _search(ids, _TITLE, kinds=("note", "blob")) == []
    assert [h.note_id for h in await _search(ids, _TITLE, include_deleted=True)] == [nid]
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        note = await nt.get_note(s, org_id=ids[0], note_id=nid, include_deleted=True)
        await nt.restore_note(s, **who, note_id=nid, expected_version=note.version)
    assert [h.note_id for h in await _search(ids, _TITLE)] == [nid]


async def test_a_title_held_at_the_review_gate_is_withheld() -> None:
    """Also when the caller asks for the bin: the gate is not an option."""
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, _TITLE, "one")
        note = await s.get_one(Note, nid)
        note.review_state = "proposed"
    for deleted in (False, True):
        kinds = ("note", "blob")
        assert await _search(ids, _TITLE, kinds=kinds, include_deleted=deleted) == []


async def test_a_note_scoped_out_has_no_title_indexed() -> None:
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, _TITLE, "one")
    for scope, title, expected in (
        ("none", None, None),
        (None, "Stork ledger", None),
        ("org", None, ("Stork ledger", None)),
    ):
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            change = {"index_scope": scope} if scope else {"title": title}
            await nt.update_note(
                s,
                org_id=ids[0],
                actor_id=ids[1],
                note_id=nid,
                expected_version=await _version(s, ids, nid),
                **change,  # type: ignore[arg-type]
            )
        assert await _title(ids, nid) == expected
        assert await _title_blobs(ids) == (0 if expected is None else 1)


@pytest.mark.parametrize("path", ["erase", "erase_elsewhere", "purge", "retention", "project"])
async def test_a_hard_delete_erases_the_title(path: str) -> None:
    ids = await _org()
    org, user = ids
    who = {"org_id": org, "actor_id": user}
    async with tenant_session(str(org), str(user)) as s:
        project = (await taxonomy.create_project(s, **who, name="A")).id
        elsewhere = (await taxonomy.create_project(s, **who, name="B")).id
        nid = await _note(s, ids, _TITLE, "one", project_id=project)
    assert await _title_blobs(ids) == 1
    # Only a person erases, from whatever project they are in.
    told: tuple[uuid.UUID, ...] = ()
    inside = str(elsewhere) if path == "erase_elsewhere" else None
    async with tenant_session(str(org), str(user), inside, actor_kind="human_api") as s:
        if path.startswith("erase"):
            told = (await note_erasure.gdpr_erase_note(s, **who, note_id=nid)).memory_blob_ids
        elif path == "project":
            await taxonomy._purge_project_subgraph(s, project_tag_id=project)
        else:
            await nt.soft_delete_note(
                s, **who, note_id=nid, expected_version=await _version(s, ids, nid)
            )
    if path == "purge":
        async with tenant_session(str(org), str(user)) as s:
            await trash.purge_rows(s, task_ids=[], note_ids=[nid])
    elif path == "retention":
        async with tenant_session(str(org), str(user)) as s:
            await entity_revisions.hard_delete_soft_deleted(s, after_days=-1)
    async with tenant_session(str(org), str(user)) as s:
        assert (await s.execute(select(func.count()).select_from(Note))).scalar_one() == 0
        texts = (await s.execute(select(MemoryBlob.text))).scalars().all()
    assert _TITLE not in texts
    assert await _title_blobs(ids) == 0
    if path.startswith("erase"):
        assert len(told) == 2, "the erasure states the title's blob and the part's"


async def test_a_rename_gives_the_title_the_facets_the_note_got_since() -> None:
    """As an edit does for a part: a tag attached after the title was indexed
    must not leave it out of a search by that tag for good."""
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "Before")
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        tag = (await taxonomy.create_tag(s, **who, kind=TagKind.generic, name="birds")).id
        await nt.attach_tag(s, **who, note_id=nid, tag_id=tag)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await nt.update_note(
            s, **who, note_id=nid, expected_version=await _version(s, ids, nid), title=_TITLE
        )
    assert tag in await _title_tags(ids, nid)
    assert [h.note_id for h in await _search(ids, _TITLE, tag_ids=[tag])] == [nid]


async def test_the_sweep_indexes_the_titles_written_before_once() -> None:
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, _TITLE, "one")
        await _note(s, ids, " \t\n", "")
        out = await _note(s, ids, "Scoped out", "two")
        await nt.update_note(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            note_id=out,
            expected_version=await _version(s, ids, out),
            index_scope="none",
        )
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        # The state the previous indexer left.
        await memory.erase_blobs_for_sources(s, sources=note_title_search.sources_of_notes([nid]))
    assert await _title(ids, nid) is None
    async with tenant_session(str(ids[0]), str(ids[1]), actor_kind="system") as s:
        assert (await note_title_search.run_backfill(s)).indexed == 1
    assert await _title(ids, nid) == (_TITLE, None)
    async with tenant_session(str(ids[0]), str(ids[1]), actor_kind="system") as s:
        assert await note_title_search.run_backfill(s) == (0, None)


# ---------------------------------------------------------------- two at once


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


def _gate(needle: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(note_search, "_EMBED_TIMEOUT_S", 90.0)
    _Gated.entered, _Gated.release, _Gated.needle = asyncio.Event(), asyncio.Event(), needle
    set_embedder_override(_Gated)


async def _rename(ids: Ids, nid: uuid.UUID, title: str) -> None:
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await nt.update_note(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            note_id=nid,
            expected_version=await _version(s, ids, nid),
            title=title,
        )


@pytest.mark.parametrize("first", ["rename", "edit"])
async def test_a_rename_and_an_edit_do_not_wait_for_each_other(
    first: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "Oldname", "oldbody")
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        part = (await note_parts.list_parts(s, org_id=ids[0], note_id=nid))[0]
        pid, pv = part.id, part.version
    _gate("Newname" if first == "rename" else "newbody", monkeypatch)

    async def edit() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await note_parts.update_part(
                s,
                org_id=ids[0],
                actor_id=ids[1],
                part_id=pid,
                expected_version=pv,
                body="newbody",
            )

    pair = [_rename(ids, nid, "Newname"), edit()]
    slow, fast = pair if first == "rename" else pair[::-1]
    t = asyncio.create_task(slow)
    await asyncio.wait_for(_Gated.entered.wait(), 60)
    await asyncio.wait_for(fast, 30)  # commits while the other embeds
    _Gated.release.set()
    await t
    assert await _title(ids, nid) == ("Newname", None)
    assert await _parts(ids, nid) == ["newbody"]


async def test_a_rename_during_the_sweep_is_what_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sweep read the old title and has not written it: the rename waits
    for it on the note's row, then finds its pointer and rewrites the blob."""
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "Oldname", "one")
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await memory.erase_blobs_for_sources(s, sources=note_title_search.sources_of_notes([nid]))
    _gate("Oldname", monkeypatch)

    async def sweep() -> None:
        async with tenant_session(str(ids[0]), str(ids[1]), actor_kind="system") as s:
            await note_title_search.run_backfill(s)

    t = asyncio.create_task(sweep())
    await asyncio.wait_for(_Gated.entered.wait(), 60)
    r = asyncio.create_task(_rename(ids, nid, "Newname"))
    await asyncio.wait({r}, timeout=1)
    _Gated.release.set()
    await asyncio.gather(t, r)
    assert await _title(ids, nid) == ("Newname", None)
    assert await _title_blobs(ids) == 1


async def test_a_move_during_the_sweep_is_where_the_title_goes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sweep read the project the note was in: left there, the title would
    be shown in a project the note has left."""
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        a = (await taxonomy.create_project(s, **who, name="A")).id
        b = (await taxonomy.create_project(s, **who, name="B")).id
        nid = await _note(s, ids, _TITLE, "one", project_id=a)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await memory.erase_blobs_for_sources(s, sources=note_title_search.sources_of_notes([nid]))
    real, reached, go = note_search.index_tag_ids, asyncio.Event(), asyncio.Event()

    async def held(session: AsyncSession, **kw: uuid.UUID) -> list[uuid.UUID]:
        got = await real(session, **kw)
        reached.set()
        await asyncio.wait_for(go.wait(), 60)
        return got

    monkeypatch.setattr(note_search, "index_tag_ids", held)

    async def sweep() -> None:
        async with tenant_session(str(ids[0]), str(ids[1]), actor_kind="system") as s:
            await note_title_search.run_backfill(s)

    async def move() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await nt.attach_tag(s, **who, note_id=nid, tag_id=b)

    t = asyncio.create_task(sweep())
    await asyncio.wait_for(reached.wait(), 60)
    m = asyncio.create_task(move())
    await asyncio.wait({m}, timeout=1)
    go.set()
    await asyncio.gather(t, m)
    assert await _title(ids, nid) == (_TITLE, b)


@pytest.mark.parametrize("move", ["client", "project"])
@pytest.mark.parametrize("content", ["title", "scope"])
async def test_a_patch_that_also_moves_the_note_does_not_deadlock_with_an_edit(
    move: str, content: str
) -> None:
    """PATCH /notes/{id} with content and a client or project, and a body save
    that starts between the two."""
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        if move == "client":
            profile = taxonomy.ClientInput(legal_name="C2")
            to = (await taxonomy.create_client(s, **who, name="C2", profile=profile)).id
        else:
            to = (await taxonomy.create_project(s, **who, name="B")).id
        nid = await _note(s, ids, "Oldname", "oldbody")
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        part = (await note_parts.list_parts(s, org_id=ids[0], note_id=nid))[0]
        pid, pv = part.id, part.version
        nv = await _version(s, ids, nid)
    moved = asyncio.Event()

    async def patch() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            what = {"title": "Newname"} if content == "title" else {"index_scope": "org"}
            await nt.update_note(s, **who, note_id=nid, expected_version=nv, **what)  # type: ignore[arg-type]
            await nt.attach_tag(s, **who, note_id=nid, tag_id=to)
            moved.set()
            await asyncio.sleep(1.5)  # the other commit reaches its index write

    async def edit() -> None:
        await moved.wait()
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await note_parts.update_part(s, **who, part_id=pid, expected_version=pv, body="newbody")

    await asyncio.wait_for(asyncio.gather(patch(), edit()), 60)
    assert await _title(ids, nid) == (
        "Newname" if content == "title" else "Oldname",
        to if move == "project" else None,
    )
    assert await _parts(ids, nid) == ["newbody"]


async def test_a_project_changing_client_reaches_a_title_being_indexed() -> None:
    """The sweep indexes an old note while its project moves to another client.
    The move is set-based and finds no title blob to re-tag yet, so it has to
    wait for the note, or the title stays under the client that was left."""
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        old, new = [
            (
                await taxonomy.create_client(
                    s, **who, name=n, profile=taxonomy.ClientInput(legal_name=n)
                )
            ).id
            for n in ("Old", "New")
        ]
        project = (await taxonomy.create_project(s, **who, name="A", client_tag_id=old)).id
        nid = await _note(s, ids, _TITLE, "one", project_id=project)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await memory.erase_blobs_for_sources(s, sources=note_title_search.sources_of_notes([nid]))

    async def move() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await taxonomy.reassign_project_client(
                s, **who, project_tag_id=project, new_client_tag_id=new
            )

    async with tenant_session(str(ids[0]), str(ids[1]), actor_kind="system") as s:
        assert (await note_title_search.run_backfill(s)).indexed == 1
        moving = asyncio.create_task(move())
        # Long enough for the move to commit, if nothing holds it.
        await asyncio.wait({moving}, timeout=1.5)
    await moving
    tags = await _title_tags(ids, nid)
    assert new in tags and old not in tags
