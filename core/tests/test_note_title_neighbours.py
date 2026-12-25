"""What reads the blob of a note's title, or locks it, beside its own index
(task c0fe1545, docs/adr/0133).

From the third independent check of the change: a title is one more blob of a
note, so whoever locked the blobs of a note in an order of their own deadlocked
with a rename, and whoever read a provenance with their own list of kinds did
not know that a title is the note's text.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from test_note_title_index import (  # type: ignore[import-not-found]
    Ids,
    _embedder,  # noqa: F401  (autouse)
    _gate,
    _Gated,
    _note,
    _org,
    _rename,
    _search,
    _title,
    _title_tags,
    _version,
)

from mycelium_core import db
from mycelium_core.db import tenant_checkpoint, tenant_session
from mycelium_core.embed_dims import EMBED_DIM_HOSTED
from mycelium_core.embedder import EmbedResult
from mycelium_core.errors import NotFoundError
from mycelium_core.models.memory_blob import BlobSource, MemoryBlob
from mycelium_core.models.note import Note
from mycelium_core.models.note_part_index_pointer import NotePartIndexPointer
from mycelium_core.models.note_title_index_pointer import NoteTitleIndexPointer
from mycelium_core.models.tag import Tag
from mycelium_core.models.task import Task
from mycelium_core.services import (
    blob_locks,
    embedding_migration,
    entity_revisions,
    memory,
    note_derivation,
    note_erasure,
    note_parts,
    row_locks,
    tag_assignment,
    task_search,
    tasks,
    taxonomy,
    trash,
)
from mycelium_core.services import notes as nt


async def _blobs(ids: Ids, nid: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    """The blob of the note's title and the one of its only part."""
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        title = select(NoteTitleIndexPointer.blob_id).where(NoteTitleIndexPointer.note_id == nid)
        part = select(NotePartIndexPointer.blob_id).where(NotePartIndexPointer.note_id == nid)
        return (await s.execute(title)).scalar_one(), (await s.execute(part)).scalar_one()


async def _counted(ids: Ids, blob_id: uuid.UUID) -> int:
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        stmt = select(MemoryBlob.access_count).where(MemoryBlob.id == blob_id)
        return (await s.execute(stmt)).scalar_one()


async def _archive(ids: Ids, tag_id: uuid.UUID) -> None:
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await s.execute(update(Tag).where(Tag.id == tag_id).values(status="archived"))


# ---------------------------------------------------------------- who locks it


async def _search_it(ids: Ids) -> None:
    await _search(ids, "heron alpha")


async def _tiers(ids: Ids) -> None:
    async with tenant_session(str(ids[0]), str(ids[1]), actor_kind="system") as s:
        await memory.recompute_tier(s, org_id=ids[0])


async def _vectors(ids: Ids) -> None:
    async with tenant_session(str(ids[0]), str(ids[1]), actor_kind="system") as s:
        await embedding_migration.run_embedding_backfill(s, ids[0])


@pytest.mark.parametrize("other", [_search_it, _tiers, _vectors])
async def test_a_save_of_title_and_text_does_not_deadlock_with(
    other: Callable[[Ids], Awaitable[None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The save has written the title's blob and is embedding the text, whose
    blob it writes next. The other one wants both, the text's first."""
    ids = await _org()
    nid = title = part = uuid.UUID(int=0)
    while title <= part:  # the tiers are written in id order
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            nid = await _note(s, ids, "heron alpha", "heron alpha body")
        title, part = await _blobs(ids, nid)
    for blob in (part, title):  # and the others in the order of the rows
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await s.execute(
                update(MemoryBlob).where(MemoryBlob.id == blob).values(embedding=None, tier="warm")
            )
    _gate("NEWBODY", monkeypatch)

    async def save() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await nt.update_note(
                s,
                org_id=ids[0],
                actor_id=ids[1],
                note_id=nid,
                expected_version=await _version(s, ids, nid),
                title="heron alpha two",
                text="heron alpha NEWBODY",
            )

    saving = asyncio.create_task(save())
    await asyncio.wait_for(_Gated.entered.wait(), 60)
    # It ends while the save holds the blob: it never waits for it.
    await asyncio.wait_for(other(ids), 30)
    _Gated.release.set()
    await saving
    assert await _title(ids, nid) == ("heron alpha two", None)


async def test_a_call_that_searches_and_then_renames_does_not_deadlock_with_a_rename() -> None:
    """An assistant's turn is one transaction: what its search returned was
    locked until its end, and a person's rename of the same note waited for it
    holding the note."""
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "heron alpha", "x")
    searched, go = asyncio.Event(), asyncio.Event()

    async def turn() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await memory.retrieve(
                s,
                org_id=ids[0],
                actor_id=ids[1],
                project_id=None,
                query="heron alpha",
                operation_id=uuid.uuid4().hex,
            )
            searched.set()
            await go.wait()
            await s.execute(select(Note.id).where(Note.id == nid).with_for_update(key_share=True))

    t = asyncio.create_task(turn())
    await searched.wait()
    await asyncio.wait_for(_rename(ids, nid, "by the person"), 30)
    go.set()
    await t
    assert await _title(ids, nid) == ("by the person", None)


async def test_what_a_search_returned_is_counted_once_the_call_has_committed() -> None:
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "heron alpha", "x")
    title, _ = await _blobs(ids, nid)
    before = await _counted(ids, title)

    async def twice(*, fail: bool) -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            for _ in range(2):
                await memory.retrieve(
                    s, **who, project_id=None, query="heron alpha", operation_id=uuid.uuid4().hex
                )
            assert await _counted(ids, title) == before
            if fail:
                raise RuntimeError("the call fails")

    with pytest.raises(RuntimeError):
        await twice(fail=True)
    assert await _counted(ids, title) == before
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        score = select(MemoryBlob.access_score).where(MemoryBlob.id == title)
        was = (await s.execute(score)).scalar_one()
    await twice(fail=False)
    assert await _counted(ids, title) == before + 2
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        assert (await s.execute(score)).scalar_one() == was + 2


async def test_a_count_that_fails_does_not_fail_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """The call has committed: its answer is due whatever becomes of the
    count."""
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "heron alpha", "x")
    title, _ = await _blobs(ids, nid)
    before = await _counted(ids, title)
    monkeypatch.setattr(db, "STAMP_LOCK_TIMEOUT_MS", "no time at all, ")
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await nt.update_note(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            note_id=nid,
            expected_version=await _version(s, ids, nid),
            title="heron two",
        )
        assert await memory.retrieve(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            project_id=None,
            query="heron alpha",
            operation_id=uuid.uuid4().hex,
        )
    assert await _title(ids, nid) == ("heron two", None)
    assert await _counted(ids, title) == before


async def test_a_blob_being_written_is_not_counted_and_the_others_are() -> None:
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "heron alpha", "heron alpha body")
    title, part = await _blobs(ids, nid)
    before = await _counted(ids, title), await _counted(ids, part)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        held = select(MemoryBlob.id).where(MemoryBlob.id == title)
        await s.execute(held.with_for_update(key_share=True))
        await asyncio.wait_for(_search_it(ids), 30)
    assert (await _counted(ids, title), await _counted(ids, part)) == (before[0], before[1] + 1)


@pytest.mark.parametrize("what", ["project", "client", "rows"])
async def test_a_purge_does_not_deadlock_with_a_rename(what: str) -> None:
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        profile = taxonomy.ClientInput(legal_name="C")
        client = (await taxonomy.create_client(s, **who, name="C", profile=profile)).id
        project = (await taxonomy.create_project(s, **who, name="A", client_tag_id=client)).id
        nid = await _note(s, ids, "Oldname", "one", project_id=project)
    await _archive(ids, project)
    await _archive(ids, client)
    renamed = asyncio.Event()

    async def rename() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            version = await _version(s, ids, nid)
            await nt.update_note(s, **who, note_id=nid, expected_version=version, title="Newname")
            renamed.set()
            await asyncio.sleep(1.5)  # the purge reaches the note

    async def purge() -> None:
        await renamed.wait()
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            if what == "project":
                await taxonomy.purge_project(s, **who, tag_id=project)
            elif what == "client":
                await taxonomy.purge_client(s, **who, tag_id=client)
            else:
                await trash.purge_rows(s, task_ids=[], note_ids=[nid])

    await asyncio.wait_for(asyncio.gather(rename(), purge()), 60)
    assert await _title(ids, nid) is None


async def test_a_note_moved_away_while_the_purge_waited_is_not_deleted() -> None:
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        a = (await taxonomy.create_project(s, **who, name="A")).id
        b = (await taxonomy.create_project(s, **who, name="B")).id
        nid = await _note(s, ids, "Kept", "one", project_id=a)
    await _archive(ids, a)
    moved = asyncio.Event()

    async def move() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await nt.attach_tag(s, **who, note_id=nid, tag_id=b)
            moved.set()
            await asyncio.sleep(1.5)

    async def purge() -> None:
        await moved.wait()
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await taxonomy.purge_project(s, **who, tag_id=a)

    await asyncio.wait_for(asyncio.gather(move(), purge()), 60)
    assert await _title(ids, nid) == ("Kept", b)


async def test_a_project_changing_client_does_not_deadlock_with_a_merge() -> None:
    """Two notes of the project, the one with the smaller id written from the
    other: a merge holds the origin first, so by id is the wrong order. A
    rename holds the smaller one while the two arrive."""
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
        pair = [await _note(s, ids, f"t{i}", f"b{i}", project_id=project) for i in range(2)]
        derived, origin = sorted(pair)
        reads = note_derivation.ReadSet()
        await reads.read_note(s, origin)
        await note_derivation.record_reads(s, org_id=ids[0], reads=reads, derived_note_id=derived)
    held, go = asyncio.Event(), asyncio.Event()

    async def rename() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            version = await _version(s, ids, derived)
            await nt.update_note(s, **who, note_id=derived, expected_version=version, title="N")
            held.set()
            await go.wait()

    async def reassign() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await taxonomy.reassign_project_client(
                s, **who, project_tag_id=project, new_client_tag_id=new
            )

    async def merge() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await note_parts.merge_notes(s, **who, source_note_id=derived, target_note_id=origin)

    tasks = [asyncio.create_task(rename())]
    await held.wait()
    for arriving in (reassign, merge):
        tasks.append(asyncio.create_task(arriving()))
        await asyncio.sleep(1)
    go.set()
    await asyncio.wait_for(asyncio.gather(*tasks), 60)


async def _project(ids: Ids, name: str, client: str | None = None) -> uuid.UUID:
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        held = None
        if client is not None:
            profile = taxonomy.ClientInput(legal_name=client)
            held = (await taxonomy.create_client(s, **who, name=client, profile=profile)).id
        return (await taxonomy.create_project(s, **who, name=name, client_tag_id=held)).id


_ORDERS = ["task first", "note first", "task moved", "nobody"]


@pytest.mark.parametrize("order", _ORDERS)
@pytest.mark.parametrize("taker", ["purge", "reassign"])
async def test_many_rows_are_taken_whatever_order_a_turn_writes_them_in(
    taker: str, order: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn holds a task or a note of the project, and writes the other
    while a purge, or a change of client, waits for the first. With nobody
    writing, the way out for a project that is never found free."""
    if order == "nobody":
        monkeypatch.setattr(row_locks, "_ROUNDS", 0)
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    project, other = await _project(ids, "A", "C"), await _project(ids, "B")
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        profile = taxonomy.ClientInput(legal_name="D")
        new = (await taxonomy.create_client(s, **who, name="D", profile=profile)).id
        nid = await _note(s, ids, "Oldname", "one", project_id=project)
        tid = (await tasks.create_task(s, **who, title="t", tag_ids=[project])).id
    await _archive(ids, project)
    first, go = asyncio.Event(), asyncio.Event()

    async def on_task(s: AsyncSession) -> None:
        if order == "task moved":
            await tag_assignment.move_to_project(
                s, **who, entity="task", entity_id=tid, project_tag_id=other
            )
        else:
            await s.execute(update(Task).where(Task.id == tid).values(title="t2"))

    async def on_note(s: AsyncSession) -> None:
        version = await _version(s, ids, nid)
        await nt.update_note(s, **who, note_id=nid, expected_version=version, title="New")

    async def turn() -> None:
        one, two = (on_note, on_task) if order == "note first" else (on_task, on_note)
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await one(s)
            first.set()
            await go.wait()
            await two(s)

    async def take() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            if taker == "purge":
                await taxonomy.purge_project(s, **who, tag_id=project)
            else:
                await taxonomy.reassign_project_client(
                    s, **who, project_tag_id=project, new_client_tag_id=new
                )

    if order == "nobody":
        await take()
    else:
        writing = asyncio.create_task(turn())
        await asyncio.wait_for(first.wait(), 30)
        taking = asyncio.create_task(take())
        await asyncio.sleep(1)  # it finds the first row held
        go.set()
        await asyncio.wait_for(asyncio.gather(writing, taking), 60)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        left = (await s.execute(select(Task.id).where(Task.id == tid))).scalars().all()
    if taker == "purge":
        assert await _title(ids, nid) is None
        assert left == ([tid] if order == "task moved" else [])
    else:
        assert new in await _title_tags(ids, nid)


async def test_the_retention_leaves_what_a_purge_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    project = await _project(ids, "A")
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "Oldname", "one", project_id=project)
        tid = (await tasks.create_task(s, **who, title="t", tag_ids=[project])).id
        version = await _version(s, ids, nid)
        await nt.soft_delete_note(s, **who, note_id=nid, expected_version=version)
        await s.execute(update(Task).where(Task.id == tid).values(deleted_at=func.now()))
    await _archive(ids, project)
    held, go = asyncio.Event(), asyncio.Event()
    real = trash.purge_rows

    async def slow(session: AsyncSession, **rows: list[uuid.UUID]) -> None:
        if not held.is_set():  # the purge, with its rows held and not yet deleted
            held.set()
            await go.wait()
        await real(session, **rows)

    monkeypatch.setattr(trash, "purge_rows", slow)

    async def purge() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await taxonomy.purge_project(s, **who, tag_id=project)

    purging = asyncio.create_task(purge())
    await asyncio.wait_for(held.wait(), 30)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        swept = entity_revisions.hard_delete_soft_deleted(s, after_days=-1)
        assert await asyncio.wait_for(swept, 30) == (0, 0)
    go.set()
    await purging
    assert await _title(ids, nid) is None


async def test_what_is_restored_while_the_bin_waits_stays() -> None:
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "Kept", "one")
        version = await _version(s, ids, nid)
        await nt.soft_delete_note(s, **who, note_id=nid, expected_version=version)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        note = await nt.get_note(s, org_id=ids[0], note_id=nid, include_deleted=True)
        version = note.version
    restored = asyncio.Event()

    async def restore() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await nt.restore_note(s, **who, note_id=nid, expected_version=version)
            restored.set()
            await asyncio.sleep(1.5)

    async def empty() -> None:
        await restored.wait()
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await trash.empty_trash(s, **who)

    await asyncio.wait_for(asyncio.gather(restore(), empty()), 60)
    assert await _title(ids, nid) == ("Kept", None)


@pytest.mark.parametrize("what", ["reassign", "purge"])
async def test_a_note_that_joins_the_project_while_its_rows_are_awaited(
    what: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One note is being saved, so the project's rows are awaited; another
    joins the project and is saved in turn, its title before its text."""
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    project = await _project(ids, "A", "C")
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        profile = taxonomy.ClientInput(legal_name="D")
        new = (await taxonomy.create_client(s, **who, name="D", profile=profile)).id
        saved = await _note(s, ids, "First", "one", project_id=project)
    if what == "purge":
        await _archive(ids, project)
    held, go = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            version = await _version(s, ids, saved)
            await nt.update_note(s, **who, note_id=saved, expected_version=version, title="Second")
            held.set()
            await go.wait()

    async def take() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            if what == "purge":
                await taxonomy.purge_project(s, **who, tag_id=project)
            else:
                await taxonomy.reassign_project_client(
                    s, **who, project_tag_id=project, new_client_tag_id=new
                )

    async def save(nid: uuid.UUID) -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            version = await _version(s, ids, nid)
            await nt.update_note(
                s, **who, note_id=nid, expected_version=version, title="Joined", text="NEWBODY"
            )
            if what == "purge":  # holding the note, and none of its blobs yet
                _Gated.entered.set()
                await _Gated.release.wait()

    holding = asyncio.create_task(hold())
    await held.wait()
    taking = asyncio.create_task(take())
    await asyncio.sleep(1)
    joined = title = part = uuid.UUID(int=0)
    while title <= part:  # the blobs are re-tagged in id order
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            joined = await _note(s, ids, "heron", "heron body")
            await nt.attach_tag(s, **who, note_id=joined, tag_id=project)
        title, part = await _blobs(ids, joined)
    _gate("NEWBODY", monkeypatch)
    saving = asyncio.create_task(save(joined))
    await asyncio.wait_for(_Gated.entered.wait(), 60)
    go.set()
    await asyncio.sleep(1.5)  # the taker reaches the note that joined
    _Gated.release.set()
    await asyncio.wait_for(asyncio.gather(holding, taking, saving), 60)
    if what == "purge":
        assert await _title(ids, joined) is None
    else:
        assert await _title(ids, joined) == ("Joined", project)
        assert new in await _title_tags(ids, joined)


async def test_a_memory_made_from_title_and_text_does_not_deadlock_with_a_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = await _org()
    nid = title = part = uuid.UUID(int=0)
    while title <= part:  # the save writes the title first, the other the text
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            nid = await _note(s, ids, "heron alpha", "heron alpha body")
        title, part = await _blobs(ids, nid)
    _gate("NEWBODY", monkeypatch)

    async def save() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await nt.update_note(
                s,
                org_id=ids[0],
                actor_id=ids[1],
                note_id=nid,
                expected_version=await _version(s, ids, nid),
                title="heron alpha two",
                text="heron alpha NEWBODY",
            )

    saving = asyncio.create_task(save())
    await asyncio.wait_for(_Gated.entered.wait(), 60)
    making = asyncio.create_task(_concept_of(ids, title, part))
    await asyncio.sleep(1.5)
    _Gated.release.set()
    await asyncio.wait_for(asyncio.gather(saving, making), 60)
    assert await _title(ids, nid) == ("heron alpha two", None)


@pytest.mark.parametrize("other", ["consolidate", "erase"])
async def test_the_blobs_of_a_set_are_taken_in_id_order(other: str) -> None:
    """Two writers of the same three blobs, let go while a third holds the
    middle one: had they started from opposite ends, each would now hold what
    the other wants."""
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    note, blobs = str(uuid.uuid4()), sorted(uuid.uuid4() for _ in range(3))
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        for blob in reversed(blobs):  # so the order of the table is the opposite
            row = {"org_id": ids[0], "namespace": "agent", "tier": "hot", "text": "heron"}
            s.add(MemoryBlob(id=blob, **row))
            await s.flush()
            s.add(BlobSource(blob_id=blob, org_id=ids[0], source_kind="note", source_id=note))
    held, go = asyncio.Event(), asyncio.Event()

    async def middle() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await blob_locks.hold_blobs(s, [blobs[1]])
            held.set()
            await go.wait()

    async def in_id_order() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await blob_locks.hold_blobs(s, blobs)

    async def the_other() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            if other == "erase":
                await memory.erase_blobs_for_sources(s, sources=[("note", note)])
            else:
                op = uuid.uuid4().hex
                await memory.consolidate(s, **who, project_id=None, blob_ids=blobs, operation_id=op)

    holding = asyncio.create_task(middle())
    await held.wait()
    pair = [asyncio.create_task(in_id_order()), asyncio.create_task(the_other())]
    await asyncio.sleep(1.5)
    go.set()
    await asyncio.wait_for(asyncio.gather(holding, *pair), 60)


async def test_what_is_held_is_all_of_what_is_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    """A note joins the project between the reading of the set and the lock."""
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    project = await _project(ids, "A")
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        there = await _note(s, ids, "There", "one", project_id=project)
        joins = await _note(s, ids, "Joins", "one")
    real, joined = row_locks._take, False

    async def take(session: AsyncSession, rows: row_locks.Rows, *, retag: bool) -> object:
        nonlocal joined
        if not joined:
            joined = True
            async with tenant_session(str(ids[0]), str(ids[1])) as s:
                await nt.attach_tag(s, **who, note_id=joins, tag_id=project)
        return await real(session, rows, retag=retag)

    monkeypatch.setattr(row_locks, "_take", take)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        held = await row_locks.hold_all(s, lambda: row_locks.rows_of_projects(s, [project]))
        assert held.note_ids == {there, joins}
        async with tenant_session(str(ids[0]), str(ids[1])) as t:
            free = select(Note.id).with_for_update(skip_locked=True)
            assert (await t.execute(free)).scalars().all() == []


async def test_a_rename_taken_back_does_not_deadlock_with_a_rename() -> None:
    """The mark of a write a savepoint took back stays, and the lock of the
    note went with it: the note is taken again before its blob."""
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "Oldname", "one")
        version = await _version(s, ids, nid)
    taken_back, renamed, go = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def tries() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            point = await s.begin_nested()
            await nt.update_note(s, **who, note_id=nid, expected_version=version, title="Tried")
            await point.rollback()
            taken_back.set()
            await renamed.wait()

    async def renames() -> None:
        await taken_back.wait()
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await nt.update_note(s, **who, note_id=nid, expected_version=version, title="Newname")
            renamed.set()
            await go.wait()

    pair = [asyncio.create_task(tries()), asyncio.create_task(renames())]
    await renamed.wait()
    await asyncio.sleep(1.5)  # the first is at its commit
    go.set()
    await asyncio.wait_for(asyncio.gather(*pair), 60)
    assert await _title(ids, nid) == ("Newname", None)


# ---------------------------------------------------------------- who reads it


async def _concept_of(ids: Ids, *blobs: uuid.UUID) -> uuid.UUID:
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        made = await memory.consolidate(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            project_id=None,
            blob_ids=list(blobs),
            operation_id=uuid.uuid4().hex,
        )
        return made.id


@pytest.mark.parametrize("which", ["title", "part"])
async def test_a_blob_that_entered_a_model_s_context_names_its_note(which: str) -> None:
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "a title", "a body")
    title, part = await _blobs(ids, nid)
    reads = note_derivation.ReadSet()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await reads.read_blobs(s, [title if which == "title" else part])
    assert set(reads.notes) == {nid}


@pytest.mark.parametrize("which", ["title", "part"])
async def test_a_memory_made_from_a_note_names_the_note_and_its_origin(which: str) -> None:
    """So the erasure of either finds it, and the retention sweep, which
    erases what a purged note was the only source of, spares it."""
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        origin = await _note(s, ids, "origin", "x")
        nid = await _note(s, ids, "a title", "a body")
        reads = note_derivation.ReadSet()
        await reads.read_note(s, origin)
        await note_derivation.record_reads(s, org_id=ids[0], reads=reads, derived_note_id=nid)
    title, part = await _blobs(ids, nid)
    concept = await _concept_of(ids, title if which == "title" else part)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        cited = select(BlobSource.source_kind, BlobSource.source_id).where(
            BlobSource.blob_id == concept
        )
        assert {("note", str(nid)), ("note", str(origin))} <= set((await s.execute(cited)).tuples())
        version = await _version(s, ids, nid)
        await nt.soft_delete_note(s, **who, note_id=nid, expected_version=version)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await entity_revisions.hard_delete_soft_deleted(s, after_days=-1)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        assert (await memory.get_blob(s, org_id=ids[0], blob_id=concept)).id == concept
    async with tenant_session(str(ids[0]), str(ids[1]), actor_kind="human_api") as s:
        told = await note_erasure.gdpr_erase_note(s, **who, note_id=origin)
    assert concept in {i for _, i in told.kept} | set(told.memory_blob_ids)


@pytest.mark.parametrize("which", ["title", "part"])
async def test_an_erasure_waits_for_a_memory_being_made_from_the_note(
    which: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "heron alpha", "stork beta")
    title, part = await _blobs(ids, nid)
    _gate("heron alpha" if which == "title" else "stork beta", monkeypatch)
    making = asyncio.create_task(_concept_of(ids, title if which == "title" else part))
    await asyncio.wait_for(_Gated.entered.wait(), 60)

    async def erase() -> note_erasure.NoteErasure:
        async with tenant_session(str(ids[0]), str(ids[1]), actor_kind="human_api") as s:
            return await note_erasure.gdpr_erase_note(
                s, org_id=ids[0], actor_id=ids[1], note_id=nid
            )

    erasing = asyncio.create_task(erase())
    await asyncio.wait({erasing}, timeout=1)
    assert not erasing.done()
    _Gated.release.set()
    concept, told = await asyncio.gather(making, erasing)
    assert concept in {i for _, i in told.kept} | set(told.memory_blob_ids)


@pytest.mark.parametrize("state", ["trashed", "gated"])
async def test_a_withheld_title_is_read_by_no_door_of_the_memory(state: str) -> None:
    """The unified search groups by note and checks the note's state itself;
    these three read the blob, and only the predicate of the pipeline knows
    whose it is."""
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "heron alpha")
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        stmt = select(NoteTitleIndexPointer.blob_id).where(NoteTitleIndexPointer.note_id == nid)
        blob = (await s.execute(stmt)).scalar_one()

    async def doors() -> tuple[bool, bool, bool]:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            hits = await memory.retrieve(
                s, **who, project_id=None, query="heron alpha", operation_id=uuid.uuid4().hex
            )
            try:
                got = (await memory.get_blob(s, org_id=ids[0], blob_id=blob)).id == blob
            except NotFoundError:
                got = False
        found: list[task_search.UnifiedHit] = await _search(ids, "heron alpha", kinds=("blob",))
        return any(h.blob.id == blob for h in hits), got, bool(found)

    assert await doors() == (True, True, True)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        if state == "trashed":
            version = await _version(s, ids, nid)
            await nt.soft_delete_note(s, **who, note_id=nid, expected_version=version)
        else:
            await s.execute(update(Note).where(Note.id == nid).values(review_state="proposed"))
    assert await doors() == (False, False, False)


@pytest.mark.parametrize("gone", ["cleared", "not indexed"])
async def test_a_memory_made_from_a_title_is_withheld_with_the_note_after_the_title_goes(
    gone: str,
) -> None:
    """The memory still holds the words the note no longer has."""
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "heron alpha", "a body")
    title, _ = await _blobs(ids, nid)
    concept = await _concept_of(ids, title)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        what = {"title": ""} if gone == "cleared" else {"index_scope": "none"}
        version = await _version(s, ids, nid)
        await nt.update_note(s, **who, note_id=nid, expected_version=version, **what)  # type: ignore[arg-type]
    assert await _title(ids, nid) is None
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        assert (await memory.get_blob(s, org_id=ids[0], blob_id=concept)).id == concept
        with pytest.raises(NotFoundError):
            await memory.get_blob(s, org_id=ids[0], blob_id=title)
        version = await _version(s, ids, nid)
        await nt.soft_delete_note(s, **who, note_id=nid, expected_version=version)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        with pytest.raises(NotFoundError):
            await memory.get_blob(s, org_id=ids[0], blob_id=concept)


async def test_a_title_is_found_from_the_checkpoint_on() -> None:
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "Oldname", "one")
        await tenant_checkpoint(s)
        assert await _title(ids, nid) == ("Oldname", None)


async def test_a_purge_erases_a_title_that_names_its_project_only_by_a_tag() -> None:
    """A blob may name its project by the tag and not by the column
    (ADR-0114), which is what the rest of the purge goes by."""
    ids = await _org()
    project = await _project(ids, "A")
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "Oldname", "one", project_id=project)
    title, _ = await _blobs(ids, nid)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await s.execute(update(MemoryBlob).where(MemoryBlob.id == title).values(project_id=None))
    await _archive(ids, project)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await taxonomy.purge_project(s, org_id=ids[0], actor_id=ids[1], tag_id=project)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        there = await s.execute(select(MemoryBlob.id).where(MemoryBlob.id == title))
        assert there.scalars().all() == []


async def test_a_rename_asked_from_another_project_reaches_the_title() -> None:
    """The request's perimeter hides the blob, which is in the note's project."""
    ids = await _org()
    who = {"org_id": ids[0], "actor_id": ids[1]}
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        a = (await taxonomy.create_project(s, **who, name="A")).id
        b = (await taxonomy.create_project(s, **who, name="B")).id
        nid = await _note(s, ids, "Oldname", "one", project_id=a)
    async with tenant_session(str(ids[0]), str(ids[1]), str(b)) as s:
        version = await _version(s, ids, nid)
        await nt.update_note(s, **who, note_id=nid, expected_version=version, title="Newname")
    assert await _title(ids, nid) == ("Newname", a)


async def test_a_rename_leaves_no_vector_of_the_old_title() -> None:
    """The hosted tier's: the sweep writes one only where it finds none, and
    not one of a text that changed while it was embedding."""
    ids = await _org()
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        nid = await _note(s, ids, "Oldname", "one")
    title, _ = await _blobs(ids, nid)
    vector = [1.0] + [0.0] * (EMBED_DIM_HOSTED - 1)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await s.execute(
            update(MemoryBlob)
            .where(MemoryBlob.id == title)
            .values(embedding_hosted=vector, model_id_hosted="m", dim_hosted=EMBED_DIM_HOSTED)
        )

    async def hosted() -> str | None:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            stmt = select(MemoryBlob.model_id_hosted).where(MemoryBlob.id == title)
            return (await s.execute(stmt)).scalar_one()

    await _rename(ids, nid, "Newname")
    assert await hosted() is None

    class Slow:
        """Embeds while a rename commits."""

        async def embed(self, text: str, *, side: object) -> EmbedResult:
            if text == "Newname":
                await _rename(ids, nid, "Newest")
            return EmbedResult(vector=vector, model_id="m", tokens=1)

    async with tenant_session(str(ids[0]), str(ids[1]), actor_kind="system") as s:
        await embedding_migration._backfill_tier(
            s,
            embedder=Slow(),  # type: ignore[arg-type]
            expected_dim=EMBED_DIM_HOSTED,
            stale=MemoryBlob.embedding_hosted.is_(None),
            set_values=lambda r: {"embedding_hosted": r.vector, "model_id_hosted": r.model_id},
            batch_size=50,
            tier="hosted",
        )
    assert await _title(ids, nid) == ("Newest", None)
    assert await hosted() is None
