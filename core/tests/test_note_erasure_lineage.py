"""The whole lineage of a text is recorded, not its last step (docs/adr/0106).

What a later ordinary act overwrites or deletes (a second merge, a revision
restored, a note thrown away in between) must not hide from the erasure where a
text came from. The ordinary cases are in ``test_verify_ef7d062d_r3_attacks``;
these are the neighbouring ones, and the locks the record takes.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy import delete, select
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _approved_distillation,
    _marker,
    _note,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
    _where,
    owner,  # noqa: F401  (fixture)
)
from test_verify_ef7d062d_r3_attacks import (  # type: ignore[import-not-found]
    _erase,
    _merge,
    _parts_with,
)

from mycelium_core.db import tenant_session
from mycelium_core.models.entity_revision import EntityRevision
from mycelium_core.models.note_derivation import GenerationSource, NoteDerivation
from mycelium_core.services import annotations, note_derivation, note_parts, trash
from mycelium_core.services import notes as nt
from mycelium_core.services import tasks as tasks_svc


async def _purge(org: uuid.UUID, user: uuid.UUID, note_id: uuid.UUID) -> None:
    async with _person(org, user) as s:
        note = await nt.get_note(s, org_id=org, note_id=note_id, include_deleted=True)
        if note.deleted_at is None:
            await nt.soft_delete_note(
                s, org_id=org, actor_id=user, note_id=note_id, expected_version=note.version
            )
    async with _person(org, user) as s:
        await trash.empty_trash(s, org_id=org, actor_id=user)


async def test_a_task_written_from_a_purged_distillation_is_emptied(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The same loss for an output that is not a note."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", f"diagnosis {m}")).id
        mid = await _approved_distillation(s, org, user, src, f"distilled {m}")
        reads = note_derivation.ReadSet()
        await reads.read_note(s, mid)
        await reads.hold(s)
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title=f"call about {m}")
        await note_derivation.record_reads(s, org_id=org, reads=reads, task_id=task.id)
    await _purge(org, user, mid)
    await _erase(org, user, src)
    assert _where(owner, m) == []


async def test_a_part_merged_twice_goes_when_the_middle_note_was_purged(
    owner: sa.Engine,  # noqa: F811
) -> None:
    org, user = await _org()
    m, own = _marker(), _marker()
    async with tenant_session(str(org), str(user)) as s:
        ids = [
            (await _note(s, org, user, "source", f"diagnosis {m}")).id,
            (await _note(s, org, user, "middle", f"middle {own}")).id,
            (await _note(s, org, user, "last", "last words")).id,
            (await _note(s, org, user, "elsewhere", "other")).id,
        ]
    # A middle note with a part of its own, which the erasure must leave.
    await _merge(org, user, ids[0], ids[1])
    await _merge(org, user, ids[1], ids[2])
    async with _person(org, user) as s:
        await nt.get_note(s, org_id=org, note_id=ids[0], include_deleted=True)
    # Only the middle one leaves the bin: the source stays, to be erased.
    async with _person(org, user) as s:
        await trash.purge_rows(s, task_ids=[], note_ids=[ids[1]])
    await _erase(org, user, ids[0])
    assert _where(owner, m) == []
    assert [p.note_id for p in await _parts_with(org, user, own)] == [ids[2]]


async def test_a_host_whose_merged_part_was_deleted_for_good_loses_its_revisions(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The part is in no table; the revisions of the host still show it."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", f"diagnosis {m}")).id
        host = (await _note(s, org, user, "host", "own words")).id
    await _merge(org, user, src, host)
    part = (await _parts_with(org, user, m))[0]
    async with _person(org, user) as s:
        await note_parts.delete_part(s, org_id=org, actor_id=user, part_id=part.id)
    assert await _parts_with(org, user, m) == []
    assert "entity_revision.snapshot" in _where(owner, m)
    await _erase(org, user, src)
    assert _where(owner, m) == []


async def test_the_erasure_leaves_a_note_written_before_the_text_arrived(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The lineage is what a note came from when it was written: a note whose
    source took in another text later, and was then thrown away, stays."""
    org, user = await _org()
    m, kept = _marker(), _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", f"diagnosis {m}")).id
        mid = (await _note(s, org, user, "middle", "own words")).id
        await _approved_distillation(s, org, user, mid, f"distilled before {kept}")
    await _merge(org, user, src, mid)
    async with _person(org, user) as s:
        note = await nt.get_note(s, org_id=org, note_id=mid)
        await nt.soft_delete_note(
            s, org_id=org, actor_id=user, note_id=mid, expected_version=note.version
        )
    async with _person(org, user) as s:
        await trash.purge_rows(s, task_ids=[], note_ids=[mid])
    await _erase(org, user, src)
    assert _where(owner, m) == []
    assert len(await _parts_with(org, user, kept)) == 1


async def test_a_deleted_revision_leaves_the_seal_of_the_one_that_restored_it() -> None:
    """The foreign key clears the pointer to a revision that is gone; nothing
    else of a sealed revision changes, and nobody clears a pointer by hand."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        note_id = (await _note(s, org, user, "n", "first")).id
    async with _person(org, user) as s:
        note = await nt.get_note(s, org_id=org, note_id=note_id)
        await nt.update_note(
            s, org_id=org, actor_id=user, note_id=note_id,
            expected_version=note.version, title="second",
        )  # fmt: skip
    async with tenant_session(str(org), str(user)) as s:
        rev = (
            await s.execute(
                select(EntityRevision.id)
                .where(EntityRevision.entity_id == note_id)
                .order_by(EntityRevision.last_edit_at)
                .limit(1)
            )
        ).scalar_one()
    async with _person(org, user) as s:
        note = await nt.get_note(s, org_id=org, note_id=note_id)
        await nt.restore_revision(
            s, org_id=org, actor_id=user, note_id=note_id, revision_id=rev,
            expected_version=note.version,
        )  # fmt: skip
    pointer = select(EntityRevision.id).where(EntityRevision.restored_from == rev)
    async with tenant_session(str(org), str(user)) as s:
        restored = (await s.execute(pointer)).scalar_one()
    with pytest.raises(sa.exc.IntegrityError, match="is sealed"):
        async with tenant_session(str(org), str(user)) as s:
            await s.execute(
                sa.update(EntityRevision)
                .where(EntityRevision.id == restored)
                .values(restored_from=None)
            )
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(delete(EntityRevision).where(EntityRevision.id == rev))
    async with tenant_session(str(org), str(user)) as s:
        left = await s.get(EntityRevision, restored)
        assert left is not None and left.restored_from is None


async def test_a_comment_purged_by_an_admin_takes_the_search_text_of_its_replies(
    owner: sa.Engine,  # noqa: F811
) -> None:
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        task_id = (await tasks_svc.create_task(s, org_id=org, actor_id=user, title="t")).id
    async with _person(org, user) as s:
        top = await annotations.create_comment(
            s, org_id=org, actor_id=user, doc_kind="task_description", doc_id=task_id, body="top"
        )
        top_id = top.id
    async with _person(org, user) as s:
        await annotations.create_comment(
            s, org_id=org, actor_id=user, doc_kind="task_description", doc_id=task_id,
            body=f"reply {m}", parent_id=top_id,
        )  # fmt: skip
    assert "memory_blobs.text" in _where(owner, m)
    async with _person(org, user) as s:
        await annotations.purge(s, org_id=org, actor_id=user, annotation_id=top_id)
    assert _where(owner, m) == []


async def test_a_writer_over_a_distant_note_and_the_erasure_of_its_origin_do_not_deadlock(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The writer reads the last note of a chain; the erasure starts from the
    first. Both take the first before the last. Repeated with fresh ids,
    because the wrong order fails only when the ids fall one way."""
    for _ in range(6):
        org, user = await _org()
        m = _marker()
        async with tenant_session(str(org), str(user)) as s:
            src = (await _note(s, org, user, "source", f"diagnosis {m}")).id
            mid = await _approved_distillation(s, org, user, src, f"distilled {m}")
            last = await _approved_distillation(s, org, user, mid, f"twice {m}")

        async def write(
            org: uuid.UUID = org, user: uuid.UUID = user, last: uuid.UUID = last
        ) -> None:
            async with tenant_session(str(org), str(user)) as s:
                reads = note_derivation.ReadSet()
                await reads.read_note(s, last)
                await reads.hold(s)
                await asyncio.sleep(0.05)
                task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="told")
                await note_derivation.record_reads(s, org_id=org, reads=reads, task_id=task.id)

        done = await asyncio.gather(write(), _erase(org, user, src), return_exceptions=True)
        assert not isinstance(done[1], BaseException), done[1]
        assert "deadlock" not in str(done[0])
        assert _where(owner, m) == []


async def test_every_step_of_a_lineage_is_recorded() -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", "one")).id
        host = (await _note(s, org, user, "host", "two")).id
        mid = await _approved_distillation(s, org, user, src, "distilled")
    await _merge(org, user, mid, host)
    async with tenant_session(str(org), str(user)) as s:
        last = await _approved_distillation(s, org, user, host, "again")
        sources = set(
            (
                await s.execute(
                    select(NoteDerivation.source_note_id).where(
                        NoteDerivation.derived_note_id == last
                    )
                )
            ).scalars()
        )
        moved = set(
            (
                await s.execute(
                    select(GenerationSource.source_note_id).where(
                        GenerationSource.moved_part_id.is_not(None),
                        GenerationSource.org_id == org,
                    )
                )
            ).scalars()
        )
        received = set(
            (
                await s.execute(
                    select(GenerationSource.source_note_id).where(
                        GenerationSource.host_note_id == host
                    )
                )
            ).scalars()
        )
    assert sources == {src, mid, host}
    assert moved == {src, mid}
    assert received == {src, mid}
