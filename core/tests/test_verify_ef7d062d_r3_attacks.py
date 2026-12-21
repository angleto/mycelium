"""Independent verification of task ef7d062d at f2f4dcb5 (docs/adr/0106):
ways the lineage of a merged part, a derived note or a comment is lost before
the erasure reads it, and writers that run while the erasure does.

Each test plants a marker, checks it is where it says before the erasure,
erases the note as the person and scans every text-like column of every table.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Sequence

import pytest
import sqlalchemy as sa
from sqlalchemy import select
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _approved_distillation,
    _marker,
    _note,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
    _source_and_target,
    _where,
    owner,  # noqa: F401  (fixture)
)
from test_note_erasure_read_set import _turn  # type: ignore[import-not-found]
from test_verify_ef7d062d_port_attacks import (  # type: ignore[import-not-found]
    _handoff,
    _task_from,
)
from test_verify_ef7d062d_r2_attacks import (  # type: ignore[import-not-found]
    _EchoLLM,
    _found,
)

from mycelium_core.db import tenant_session
from mycelium_core.models.annotation import Annotation
from mycelium_core.models.entity_revision import EntityRevision
from mycelium_core.models.note import Note
from mycelium_core.models.note_part import NotePart
from mycelium_core.services import (
    annotations,
    note_derivation,
    note_erasure,
    note_parts,
    task_leases,
    trash,
)
from mycelium_core.services import notes as nt
from mycelium_core.services import tasks as tasks_svc


async def _erase(org: uuid.UUID, user: uuid.UUID, note_id: uuid.UUID) -> note_erasure.NoteErasure:
    async with _person(org, user) as s:
        return await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note_id)


async def _merge(org: uuid.UUID, user: uuid.UUID, source: uuid.UUID, target: uuid.UUID) -> None:
    async with _person(org, user) as s:
        await note_parts.merge_notes(
            s, org_id=org, actor_id=user, source_note_id=source, target_note_id=target
        )


async def _parts_with(org: uuid.UUID, user: uuid.UUID, words: str) -> list[NotePart]:
    async with tenant_session(str(org), str(user)) as s:
        return list(
            (await s.execute(select(NotePart).where(NotePart.body.contains(words)))).scalars()
        )


async def test_a_part_merged_twice_goes_with_the_note_it_came_from(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """source -> first host -> second host: the part now names the first host."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = await _note(s, org, user, "source", f"diagnosis {m}")
        h1 = await _note(s, org, user, "first host", "own words one")
        h2 = await _note(s, org, user, "second host", "own words two")
        ids = (src.id, h1.id, h2.id)
    await _merge(org, user, ids[0], ids[1])
    await _merge(org, user, ids[1], ids[2])
    assert [p.note_id for p in await _parts_with(org, user, m)] == [ids[2]]
    await _erase(org, user, ids[0])
    assert _where(owner, m) == []


async def test_a_merged_part_brought_back_by_a_revision_goes(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The host's merged part is removed, then an earlier revision of the host
    is restored: the part is back under its id."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = await _note(s, org, user, "source", f"diagnosis {m}")
        host = await _note(s, org, user, "host", "own words")
        src_id, host_id = src.id, host.id
    await _merge(org, user, src_id, host_id)
    # An edit of the host's own part: the revision restored below.
    own = (await _parts_with(org, user, "own words"))[0]
    async with _person(org, user) as s:
        await note_parts.update_part(
            s,
            org_id=org,
            actor_id=user,
            part_id=own.id,
            expected_version=own.version,
            body="own words, edited",
        )
    async with tenant_session(str(org), str(user)) as s:
        rev = (
            (
                await s.execute(
                    select(EntityRevision)
                    .where(EntityRevision.entity_id == host_id)
                    .order_by(EntityRevision.last_edit_at.desc())
                )
            )
            .scalars()
            .first()
        )
        assert rev is not None and m in str(rev.snapshot)
        rev_id = rev.id
    part = (await _parts_with(org, user, m))[0]
    async with _person(org, user) as s:
        await note_parts.trash_part(s, org_id=org, actor_id=user, part_id=part.id)
    async with _person(org, user) as s:
        note = await s.get(Note, host_id)
        assert note is not None
        await nt.restore_revision(
            s,
            org_id=org,
            actor_id=user,
            note_id=host_id,
            revision_id=rev_id,
            expected_version=note.version,
        )
    assert [p.id for p in await _parts_with(org, user, m)] == [part.id]
    await _erase(org, user, src_id)
    assert _where(owner, m) == []


@pytest.mark.parametrize("how", ["merged into a note", "distilled again"])
async def test_what_came_through_a_purged_derivative_goes(
    owner: sa.Engine,  # noqa: F811
    how: str,
) -> None:
    """source -> distillation -> a note that stays; the distillation is thrown
    away and the bin emptied before the source is erased."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = await _note(s, org, user, "source", f"diagnosis {m}")
        host = await _note(s, org, user, "host", "own words")
        mid = await _approved_distillation(s, org, user, src.id, f"distilled {m}")
        src_id, host_id = src.id, host.id
    if how == "merged into a note":
        await _merge(org, user, mid, host_id)
    else:
        async with tenant_session(str(org), str(user)) as s:
            await _approved_distillation(s, org, user, mid, f"distilled twice {m}")
        async with _person(org, user) as s:
            gone = await s.get(Note, mid)
            assert gone is not None
            await nt.soft_delete_note(
                s, org_id=org, actor_id=user, note_id=mid, expected_version=gone.version
            )
    async with _person(org, user) as s:
        await trash.empty_trash(s, org_id=org, actor_id=user)
    assert len(await _parts_with(org, user, m)) == 2
    await _erase(org, user, src_id)
    assert _where(owner, m) == []


async def test_a_reply_under_a_comment_a_model_wrote_leaves_no_search_text(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The foreign key takes the replies with the comment; the search blob of
    a reply has no foreign key to it."""
    org, user = await _org()
    m, said = _marker(), _marker()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "visit", f"diagnosis {m}")
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="call")
        note_id, task_id = note.id, task.id
        reads = note_derivation.ReadSet()
        await reads.read_note(s, note_id)
        await reads.hold(s)
        c = await tasks_svc.add_comment(
            s, org_id=org, actor_id=user, task_id=task_id, body=f"told {m}"
        )
        await note_derivation.record_reads(s, org_id=org, reads=reads, comment_id=c.id)
        parent = c.id
    async with _person(org, user) as s:
        await annotations.create_comment(
            s,
            org_id=org,
            actor_id=user,
            doc_kind="task_description",
            doc_id=task_id,
            body=f"so it is {m}, {said}",
            parent_id=parent,
        )
    assert "memory_blobs.text" in _where(owner, said)
    await _erase(org, user, note_id)
    async with tenant_session(str(org), str(user)) as s:
        left = (
            (await s.execute(select(Annotation.id).where(Annotation.body.contains(said))))
            .scalars()
            .all()
        )
    assert left == []  # the cascade took it
    assert _where(owner, m) == []


async def test_a_take_that_waits_on_the_erasure_freezes_no_text(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The take starts while the erasure is open and ends after it commits."""
    org, user = await _org()
    m = _marker()
    note_id, task_id = await _task_from(org, user, m)

    async def take() -> None:
        async with _person(org, user) as s:
            await task_leases.acquire(s, org_id=org, actor_id=user, task_id=task_id)

    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note_id)
        running = asyncio.create_task(take())
        await asyncio.sleep(1)
        assert not running.done()
    await running
    assert _where(owner, m) == []


async def test_an_edit_that_waits_on_the_erasure_brings_nothing_back(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """A merge of the source that starts while the erasure is open."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = await _note(s, org, user, "source", f"diagnosis {m}")
        host = await _note(s, org, user, "host", "own words")
        src_id, host_id = src.id, host.id
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src_id)
        running = asyncio.create_task(_merge(org, user, src_id, host_id))
        await asyncio.sleep(1)
    await asyncio.gather(running, return_exceptions=True)
    assert _where(owner, m) == []


async def test_a_merge_open_when_the_erasure_starts_leaves_nothing(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The other order: the merge has moved the parts and has not committed."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = await _note(s, org, user, "source", f"diagnosis {m}")
        host = await _note(s, org, user, "host", "own words")
        src_id, host_id = src.id, host.id
    async with _person(org, user) as s:
        await note_parts.merge_notes(
            s, org_id=org, actor_id=user, source_note_id=src_id, target_note_id=host_id
        )
        running = asyncio.create_task(_erase(org, user, src_id))
        await asyncio.sleep(1)
    await running
    assert _where(owner, m) == []


async def test_the_erasure_leaves_what_it_does_not_name(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The host's own words, a second source merged into the same host, and a
    note of another workspace with the same text stay."""
    org, user = await _org()
    org2, user2 = await _org()
    m, own, other = _marker(), _marker(), _marker()
    async with tenant_session(str(org2), str(user2)) as s:
        await _note(s, org2, user2, "elsewhere", f"same words {m}")
    async with tenant_session(str(org), str(user)) as s:
        src = await _note(s, org, user, "source", f"diagnosis {m}")
        second = await _note(s, org, user, "second", f"another {other}")
        host = await _note(s, org, user, "host", f"own {own}")
        ids = (src.id, second.id, host.id)
    await _merge(org, user, ids[0], ids[2])
    await _merge(org, user, ids[1], ids[2])
    await _erase(org, user, ids[0])
    async with tenant_session(str(org), str(user)) as s:
        body = await nt.get_body(s, note_id=ids[2])
    assert own in body and other in body and m not in body
    assert len(await _parts_with(org2, user2, m)) == 1
    assert await _parts_with(org, user, m) == []


@pytest.mark.parametrize("through_a_host", [False, True], ids=["source", "host"])
async def test_a_handoff_written_after_the_erasure_is_refused(
    owner: sa.Engine,  # noqa: F811
    through_a_host: bool,
) -> None:
    """The erasure commits between the turn's read and its handoff. Taking
    ``reads.hold`` out of ``write_task_handoff`` made this fail and nothing
    else in the erasure's tests."""
    org, user, src, target, m = await _source_and_target(through_a_host)
    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="call")
        task_id = task.id
    calls = {"n": 0}

    class _Model(_EchoLLM):
        async def complete(self, **kw: object) -> object:  # type: ignore[override]
            calls["n"] += 1
            if calls["n"] == 2:
                await _erase(org, user, src)
            return await super().complete(**kw)  # type: ignore[arg-type]

    def answer(msgs: Sequence[tuple[str, str]]) -> str:
        if calls["n"] == 1:
            return json.dumps({"tool": "get_note", "args": {"id": str(target)}})
        if calls["n"] == 2:
            args = {"id": str(task_id), "handoff": _handoff(f"told {_found(msgs, m)}")}
            return json.dumps({"tool": "write_task_handoff", "args": args})
        return json.dumps({"tool": "finish", "args": {"output": "done"}})

    await _turn(org, user, _Model(answer))
    assert calls["n"] >= 2
    assert _where(owner, m) == []
