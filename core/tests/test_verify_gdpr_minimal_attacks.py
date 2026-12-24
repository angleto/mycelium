"""The erasure of a note must not take what somebody else put in, or wrote."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _marker,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
    owner,  # noqa: F401  (fixture)
)
from test_note_erasure_read_set import _scripted, _turn  # type: ignore[import-not-found]
from test_note_erasure_rule import (  # type: ignore[import-not-found]
    _distillation,
    _edited_distillation,
    _erase,
    _host,
    _other,
    _part_of,
    _pattern,
    _source,
    _task,
)
from test_verify_ef7d062d_r2_attacks import _found  # type: ignore[import-not-found]

from mycelium_core.db import tenant_session
from mycelium_core.models.memory_blob import BlobSource
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.services import attachments as attachments_svc
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import note_parts, task_checklist, taxonomy, trash
from mycelium_core.services import notes as nt
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.note_erasure import KeptKind, gdpr_erase_note

Ids = tuple[uuid.UUID, uuid.UUID]


async def _with_a_file(ids: Ids, note_id: uuid.UUID) -> None:
    async with _person(*ids) as s:
        await attachments_svc.add_attachment(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            note_id=note_id,
            filename="scan.txt",
            mime_type="text/plain",
            data=b"the report I scanned",
        )


async def _with_a_checklist(ids: Ids, note_id: uuid.UUID) -> None:
    async with _person(*ids) as s:
        await task_checklist.add_item(
            s, org_id=ids[0], actor_id=ids[1], note_id=note_id, text="call the lawyer"
        )


async def _with_a_part(ids: Ids, note_id: uuid.UUID) -> None:
    async with _person(*ids) as s:
        await note_parts.create_part(
            s, org_id=ids[0], actor_id=ids[1], note_id=note_id, body="my own part"
        )


async def _with_my_note_merged_in(ids: Ids, note_id: uuid.UUID) -> None:
    mine = await _other(ids, "mine")
    async with _person(*ids) as s:
        await note_parts.merge_notes(
            s, org_id=ids[0], actor_id=ids[1], source_note_id=mine, target_note_id=note_id
        )


async def _with_an_edit_then_binned(ids: Ids, note_id: uuid.UUID) -> None:
    async with _person(*ids) as s:
        part = await _part_of(s, note_id)
        await note_parts.append_to_part(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            part_id=part.id,
            expected_version=part.version,
            chunk=" and what I think",
        )
    async with _person(*ids) as s:
        note = await nt.get_note(s, org_id=ids[0], note_id=note_id)
        await nt.soft_delete_note(
            s, org_id=ids[0], actor_id=ids[1], note_id=note_id, expected_version=note.version
        )


async def _dictated_over_telegram(ids: Ids, note_id: uuid.UUID) -> None:
    """The person dictates the text: the model reads nothing else."""
    await _turn(
        *ids,
        _scripted(
            lambda _: ("update_note", {"id": str(note_id), "text": "exactly what I dictated"})
        ),
    )


async def _by_an_agent(ids: Ids, note_id: uuid.UUID) -> None:
    async with tenant_session(
        str(ids[0]), str(ids[1]), actor_kind="mcp_token", actor_subject_id=str(uuid.uuid4())
    ) as s:
        part = await _part_of(s, note_id)
        await note_parts.update_part(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            part_id=part.id,
            expected_version=part.version,
            body="what I asked my agent to write",
        )


WORK: dict[str, Callable[[Ids, uuid.UUID], Awaitable[None]]] = {
    "a part": _with_a_part,
    "a note of theirs merged in": _with_my_note_merged_in,
    "an append, then the bin": _with_an_edit_then_binned,
    "a file": _with_a_file,
    "a checklist item": _with_a_checklist,
    "a text dictated over Telegram": _dictated_over_telegram,
    "an edit asked of an agent": _by_an_agent,
}


async def _exists(ids: Ids, note_id: uuid.UUID) -> bool:
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        found = await s.execute(select(Note.id).where(Note.id == note_id))
        return found.first() is not None


@pytest.mark.parametrize("work", WORK)
async def test_a_distillation_a_person_worked_on_stays(
    owner: sa.Engine,  # noqa: F811
    work: str,
) -> None:
    ids, m = await _org(), _marker()
    src = await _source(ids, m)
    _, note_id = await _distillation(ids, src, m)
    await WORK[work](ids, note_id)
    await _erase(ids, src)
    assert await _exists(ids, note_id)


async def test_a_pattern_whose_other_source_was_deleted_for_good_stays(
    owner: sa.Engine,  # noqa: F811
) -> None:
    ids, m = await _org(), _marker()
    src = await _source(ids, m)
    _, pattern = await _pattern(ids, src, m)
    async with _person(*ids) as s:
        other = (
            await s.execute(select(Note.id).where(Note.id.not_in([src, pattern])))
        ).scalar_one()
        note = await nt.get_note(s, org_id=ids[0], note_id=other)
        await nt.soft_delete_note(
            s, org_id=ids[0], actor_id=ids[1], note_id=other, expected_version=note.version
        )
    async with _person(*ids) as s:
        await trash.empty_trash(s, org_id=ids[0], actor_id=ids[1])
    assert not await _exists(ids, other)
    await _erase(ids, src)
    assert await _exists(ids, pattern)


async def test_a_note_written_from_it_and_from_my_task_stays(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The assistant reads the note and a task the person wrote, and writes one
    note from both."""
    ids, m = await _org(), _marker()
    src = await _source(ids, m)
    async with _person(*ids) as s:
        task = await tasks_svc.create_task(
            s, org_id=ids[0], actor_id=ids[1], title="the plan I wrote", description="my plan"
        )
    shown: list[str] = []

    def write(msgs: Any) -> tuple[str, dict[str, str]]:
        said = "\n".join(t for _, t in msgs)
        shown.append(said)
        return "create_note", {"title": "both", "text": f"the plan I wrote; {_found(msgs, m)}"}

    await _turn(
        *ids,
        _scripted(
            lambda _: ("get_note", {"id": str(src)}),
            lambda _: ("get_task", {"id": str(task.id)}),
            write,
        ),
    )
    assert "my plan" in shown[0] and m in shown[0]
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        both = (await s.execute(select(Note.id).where(Note.title == "both"))).scalar_one()
    await _erase(ids, src)
    assert await _exists(ids, both)


async def test_a_memory_the_person_wrote_stays(owner: sa.Engine) -> None:  # noqa: F811
    """As ``POST /memory/blobs`` writes it, from the person's own session."""
    ids, m = await _org(), _marker()
    src = await _source(ids, m)
    async with _person(*ids) as s:
        blob = (
            await memory_svc.write_memory(
                s,
                org_id=ids[0],
                actor_id=ids[1],
                project_id=None,
                text_body="what I concluded, in my words",
                operation_id=uuid.uuid4().hex,
                sources=[("note", str(src))],
            )
        ).blob
    res = await _erase(ids, src)
    assert blob.id not in res.memory_blob_ids


@pytest.mark.parametrize("surface", ["part", "title"])
async def test_an_edit_open_when_the_erasure_starts_is_not_lost(
    owner: sa.Engine,  # noqa: F811
    surface: str,
) -> None:
    """The person edits the distillation; the edit commits while the erasure of
    the source is waiting. An edit saved is an edit: the note stays, or the edit
    is refused."""
    ids, m = await _org(), _marker()
    src = await _source(ids, m)
    _, note_id = await _distillation(ids, src, m)
    written, commit = asyncio.Event(), asyncio.Event()

    async def edit() -> None:
        async with _person(*ids) as s:
            if surface == "part":
                part = await _part_of(s, note_id)
                await note_parts.update_part(
                    s,
                    org_id=ids[0],
                    actor_id=ids[1],
                    part_id=part.id,
                    expected_version=part.version,
                    body="my own reading",
                )
            else:
                note = await nt.get_note(s, org_id=ids[0], note_id=note_id)
                await nt.update_note(
                    s,
                    org_id=ids[0],
                    actor_id=ids[1],
                    note_id=note_id,
                    expected_version=note.version,
                    title="my title",
                )
            await s.flush()
            written.set()
            await commit.wait()

    editing = asyncio.create_task(edit())
    await written.wait()
    erasing = asyncio.create_task(_erase(ids, src))
    await asyncio.sleep(1.5)
    commit.set()
    edited, _ = await asyncio.wait_for(
        asyncio.gather(editing, erasing, return_exceptions=True), timeout=30
    )
    assert isinstance(edited, DBAPIError) or await _exists(ids, note_id)


async def test_the_ordinary_acts_work_from_a_request_of_one_project(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The erasure, the bin, a merge and a task edit, all with
    ``X-Project-Id``: a memory of another project cites what went and a note that stays."""
    ids, m = await _org(), _marker()
    org, user = ids
    async with _person(*ids) as s:
        here, there = [
            await taxonomy.create_project(s, org_id=org, actor_id=user, name=n)
            for n in ("here", "there")
        ]
        p_here, p_there = here.id, there.id
    async with _person(*ids) as s:
        src, binned, kept = [
            (
                await nt.create_note(
                    s,
                    org_id=org,
                    actor_id=user,
                    kind=NoteKind.text,
                    title=title,
                    text=f"{title} {m}",
                    project_id=p_there,
                )
            ).id
            for title in ("visit", "binned", "kept")
        ]
    _, task_id = await _task(ids, src, m)
    _, edited = await _edited_distillation(ids, src, m)
    _, host = await _host(ids, src, m)
    async with tenant_session(str(org), str(user)) as s:
        blobs = [
            (
                await memory_svc.write_blob(
                    s,
                    org_id=org,
                    actor_id=user,
                    project_id=p_there,
                    text_body=f"over there {i} {uuid.uuid4().hex}",
                    operation_id=uuid.uuid4().hex,
                    sources=cited,
                )
            ).id
            for i, cited in enumerate(
                (
                    [("note", str(src)), ("note", str(kept))],
                    [("note", str(src)), ("note", str(binned))],
                )
            )
        ]

    def request() -> Any:
        return _person(org, user, str(p_here))

    async with request() as s:
        res = await gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src)
    assert {i for k, i in res.kept if k is KeptKind.memory} >= set(blobs)
    async with request() as s:
        note = await nt.get_note(s, org_id=org, note_id=binned)
        await nt.soft_delete_note(
            s, org_id=org, actor_id=user, note_id=binned, expected_version=note.version
        )
    async with request() as s:
        await trash.empty_trash(s, org_id=org, actor_id=user)
    async with request() as s:
        await note_parts.merge_notes(
            s, org_id=org, actor_id=user, source_note_id=edited, target_note_id=host
        )
    async with request() as s:
        task = await tasks_svc.get_task(s, org_id=org, task_id=task_id)
        await tasks_svc.update_task(
            s,
            org_id=org,
            actor_id=user,
            task_id=task_id,
            expected_version=task.version,
            values={"title": "call him"},
        )
    async with tenant_session(str(org), str(user)) as s:
        left = (
            await s.execute(select(BlobSource.source_kind).where(BlobSource.blob_id == blobs[0]))
        ).scalars()
        assert list(left) == ["note"]


#: Where the id of an erased note may stay: the log, the bus and the seals name
#: what happened; the merged part keeps where it came from (ADR-0106, Limits).
_NAMES_WHAT_HAPPENED = {"activity_log", "event_outbox", "note_part.merged_from_note_id"}

#: The assistant of the test copies the whole answer of ``get_note``, id included.
_TEXT = {"description", "text", "body", "snapshot", "fts", "fts_lang"}


async def test_no_row_still_points_at_what_went(owner: sa.Engine) -> None:  # noqa: F811
    ids, m = await _org(), _marker()
    src = await _source(ids, m)
    await _task(ids, src, m)
    await _edited_distillation(ids, src, m)
    await _distillation(ids, src, m)
    await _with_a_file(ids, src)
    await _with_a_checklist(ids, src)
    await _host(ids, src, m)
    res = await _erase(ids, src)
    found: set[str] = set()
    with owner.connect() as c:
        tables = c.execute(
            sa.text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        ).scalars()
        for table in list(tables):
            for gone in (*res.note_ids, *res.part_ids):
                rows = c.execute(
                    sa.text(f'SELECT to_jsonb(t) FROM "{table}" t WHERE t::text LIKE :g'),  # noqa: S608  (catalogue name)
                    {"g": f"%{gone}%"},
                ).scalars()
                for row in rows:
                    found |= {
                        f"{table}.{k}"
                        for k, v in row.items()
                        if k not in _TEXT and str(gone) in str(v)
                    }
    left = {f for f in found if f not in _NAMES_WHAT_HAPPENED} - {
        f for f in found if f.split(".")[0] in _NAMES_WHAT_HAPPENED
    }
    assert left == set()
