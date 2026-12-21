"""Every path that inserts a note part writes the activity row of its creation
in the same transaction, naming the task its note is of (task 210eddd0,
docs/adr/0125): that row is all there is to say whose handoff a part is.

Two halves. Each path is run and the parts it left are matched with their
rows; and the source is searched for a part inserted anywhere but in
``note_part_rows.insert_part``, which is what makes the list of paths
complete: a new one cannot be added beside the function unseen.

Observed failing on 2026-12-21 on 2f167276: every path but ``create_part``
(at the end and at a position) and the return from the bin, and the search,
which found the three other insert sites.
"""

from __future__ import annotations

import ast
import re
import uuid
from collections.abc import Awaitable, Callable, Iterator
from decimal import Decimal
from pathlib import Path

import pytest
from _fake_ai import FakeSTT
from _fake_embedder import FakeEmbedder
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_task_close_check import AGENT, PERSON, _Org, _org  # type: ignore[import-not-found]

from mycelium_core.embedder import set_embedder_override
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.note_link import NoteTaskLink
from mycelium_core.models.note_part import NotePart
from mycelium_core.services import billing
from mycelium_core.services import entity_revisions as revisions_svc
from mycelium_core.services import note_links as note_links_svc
from mycelium_core.services import note_parts as parts_svc
from mycelium_core.services import notes as notes_svc

_ROOT = Path(__file__).resolve().parents[2]
_INSERTS = "core/src/mycelium_core/services/note_part_rows.py"


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _empty(o: _Org, s: AsyncSession, task_id: uuid.UUID) -> Note:
    """A work note of the task with no part yet."""
    note = await notes_svc.create_note_for_task(
        s, org_id=o.org, actor_id=o.user, task_id=task_id, title="work"
    )
    assert not await parts_svc.list_parts(s, org_id=o.org, note_id=note.id)
    return note


async def _version(s: AsyncSession, note_id: uuid.UUID) -> int:
    return (await s.execute(select(Note.version).where(Note.id == note_id))).scalar_one()


async def _born_with_text(o: _Org, task_id: uuid.UUID) -> None:
    async with o.session(PERSON) as s:
        await notes_svc.create_note_for_task(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, title="t", text="body"
        )


async def _body_saved(o: _Org, task_id: uuid.UUID) -> None:
    async with o.session(PERSON) as s:
        note = await _empty(o, s, task_id)
        await notes_svc.update_note(
            s,
            org_id=o.org,
            actor_id=o.user,
            note_id=note.id,
            expected_version=await _version(s, note.id),
            text="body",
        )


async def _title_autosaved(o: _Org, task_id: uuid.UUID) -> None:
    """The web's autosave of a title sends the body as it is: empty."""
    async with o.session(PERSON) as s:
        note = await _empty(o, s, task_id)
        await notes_svc.update_note(
            s,
            org_id=o.org,
            actor_id=o.user,
            note_id=note.id,
            expected_version=await _version(s, note.id),
            title="renamed",
            text="",
        )


async def _linked_and_written_in_one_call(o: _Org, task_id: uuid.UUID) -> None:
    async with o.session(PERSON) as s:
        note = await notes_svc.create_note(
            s, org_id=o.org, actor_id=o.user, kind=NoteKind.text, title="t"
        )
        await notes_svc.update_note(
            s,
            org_id=o.org,
            actor_id=o.user,
            note_id=note.id,
            expected_version=await _version(s, note.id),
            text="body",
            task_id=task_id,
        )


async def _appended(o: _Org, task_id: uuid.UUID) -> None:
    async with o.session(PERSON) as s:
        note = await _empty(o, s, task_id)
        await notes_svc.append_to_note_field(
            s, org_id=o.org, actor_id=o.user, note_id=note.id, target="transcript", text="body"
        )


async def _transcribed(o: _Org, task_id: uuid.UUID) -> None:
    async with o.session(PERSON) as s:
        await billing.grant_credits(s, org_id=o.org, actor_id=o.user, amount=Decimal(1000))
        for model in ("fake-stt", FakeEmbedder.model_id):
            await billing.upsert_rate_card(
                s,
                org_id=o.org,
                actor_id=o.user,
                model_id=model,
                provider="local",
                values={
                    "credits_per_input": Decimal("0.001"),
                    "credits_per_output": Decimal("0.001"),
                },
            )
        note = await notes_svc.create_note(
            s,
            org_id=o.org,
            actor_id=o.user,
            kind=NoteKind.voice,
            audio_ref="s3://voice",
            audio_seconds=30,
        )
        await note_links_svc.ensure_artifact_link(
            s, org_id=o.org, actor_id=o.user, note_id=note.id, task_id=task_id
        )
        await notes_svc.transcribe(
            s,
            org_id=o.org,
            actor_id=o.user,
            note_id=note.id,
            operation_id=uuid.uuid4().hex,
            stt=FakeSTT(),
        )


async def _added(o: _Org, task_id: uuid.UUID) -> None:
    async with o.session(PERSON) as s:
        note = await _empty(o, s, task_id)
        await parts_svc.create_part(s, org_id=o.org, actor_id=o.user, note_id=note.id, body="last")
        await parts_svc.create_part(
            s, org_id=o.org, actor_id=o.user, note_id=note.id, body="first", ord=0
        )


async def _restore(o: _Org, note_id: uuid.UUID, *, flat: bool) -> None:
    """The note taken back to a snapshot of now, after its parts are gone;
    ``flat`` is a snapshot from before they carried the parts."""
    async with o.session(PERSON) as s:
        note = await notes_svc.get_note(s, org_id=o.org, note_id=note_id)
        snapshot = await revisions_svc.snapshot_note(s, note)
        if flat:
            del snapshot["parts"]
        await revisions_svc.append(
            s,
            org_id=o.org,
            entity_kind=revisions_svc.ENTITY_KIND_NOTE,
            entity_id=note_id,
            actor_id=o.user,
            snapshot=snapshot,
            changed_fields=["transcript"],
            channel="api",
            version_from=note.version,
            version_to=note.version,
        )
    async with o.session(PERSON) as s:
        revision_id = (
            await revisions_svc.list_revisions(
                s, entity_kind=revisions_svc.ENTITY_KIND_NOTE, entity_id=note_id, limit=1
            )
        )[0].id
    async with o.session(PERSON) as s:
        for part in await parts_svc.list_parts(s, org_id=o.org, note_id=note_id):
            await parts_svc.delete_part(s, org_id=o.org, actor_id=o.user, part_id=part.id)
    async with o.session(PERSON) as s:
        await notes_svc.restore_revision(
            s,
            org_id=o.org,
            actor_id=o.user,
            note_id=note_id,
            revision_id=revision_id,
            expected_version=await _version(s, note_id),
        )


async def _back_from_a_revision(o: _Org, task_id: uuid.UUID) -> None:
    await _added(o, task_id)
    await _restore(o, await _only_note(o, task_id), flat=False)


async def _back_from_a_flat_revision(o: _Org, task_id: uuid.UUID) -> None:
    await _added(o, task_id)
    await _restore(o, await _only_note(o, task_id), flat=True)


async def _back_from_the_bin(o: _Org, task_id: uuid.UUID) -> None:
    await _added(o, task_id)
    note_id = await _only_note(o, task_id)
    async with o.session(PERSON) as s:
        part = (await parts_svc.list_parts(s, org_id=o.org, note_id=note_id))[0]
        part_id = part.id
        await parts_svc.trash_part(s, org_id=o.org, actor_id=o.user, part_id=part_id)
    async with o.session(PERSON) as s:
        await parts_svc.restore_part(s, org_id=o.org, actor_id=o.user, part_id=part_id)


async def _only_note(o: _Org, task_id: uuid.UUID) -> uuid.UUID:
    async with o.session(PERSON) as s:
        return (
            await s.execute(select(NoteTaskLink.note_id).where(NoteTaskLink.task_id == task_id))
        ).scalar_one()


_PATHS: dict[str, Callable[[_Org, uuid.UUID], Awaitable[None]]] = {
    "born_with_text": _born_with_text,
    "body_saved": _body_saved,
    "title_autosaved": _title_autosaved,
    "linked_and_written_in_one_call": _linked_and_written_in_one_call,
    "appended": _appended,
    "transcribed": _transcribed,
    "added": _added,
    "back_from_a_revision": _back_from_a_revision,
    "back_from_a_flat_revision": _back_from_a_flat_revision,
    "back_from_the_bin": _back_from_the_bin,
}


@pytest.mark.parametrize("path", list(_PATHS))
async def test_a_part_never_stands_without_the_row_of_its_insert(path: str) -> None:
    o = await _org()
    task_id = await o.task()
    await _PATHS[path](o, task_id)
    async with o.session(PERSON) as s:
        parts = (await s.execute(select(NotePart.id, NotePart.created_at))).all()
        rows = (
            await s.execute(
                select(
                    ActivityLog.entity_id, ActivityLog.ts, ActivityLog.action, ActivityLog.diff
                ).where(ActivityLog.entity == "note_part")
            )
        ).all()
    assert parts, "the path inserted nothing"
    for part_id, created_at in parts:
        mine = [r for r in rows if r.entity_id == part_id]
        # The insert's own row: of its transaction, whose time both carry.
        assert [r.action for r in mine if r.ts == created_at] in (["create"], ["restore"])
        # And one creation, of the task the note was then of.
        assert [r.diff.get("task_id") for r in mine if r.action == "create"] == [str(task_id)]


async def test_a_return_does_not_give_a_part_to_the_task_linked_now() -> None:
    """A part put back, from the bin or from a revision, is the part it was:
    its creation says whose it is, and the links it finds do not."""
    o = await _org()
    first, second = await o.task(), await o.task()
    await _added(o, first)
    note_id = await _only_note(o, first)
    async with o.session(PERSON) as s:
        await note_links_svc.clear_artifact_links(s, org_id=o.org, actor_id=o.user, note_id=note_id)
        await note_links_svc.ensure_artifact_link(
            s, org_id=o.org, actor_id=o.user, note_id=note_id, task_id=second
        )
    await _restore(o, note_id, flat=False)
    async with o.session(AGENT) as s:
        named = (
            await s.execute(
                select(ActivityLog.diff["task_id"].astext).where(
                    ActivityLog.entity == "note_part", ActivityLog.diff.has_key("task_id")
                )
            )
        ).scalars()
        assert set(named) == {str(first)}


def test_a_part_is_inserted_in_one_place() -> None:
    """No other module builds the row or writes the table itself."""
    table = re.compile(r"insert\s+into\s+(?:public\.)?note_part\b", re.IGNORECASE)
    core_insert = {"insert", "pg_insert", "bulk_insert_mappings", "bulk_save_objects"}
    found: set[str] = set()
    for source in (
        "core/src",
        "api/src",
        "mcp/src",
        "worker",
        "cli/src",
        "core/migrations/versions",
    ):
        files = list((_ROOT / source).rglob("*.py"))
        assert files, source
        for path in files:
            text = path.read_text()
            if table.search(text):
                found.add(str(path.relative_to(_ROOT)))
                continue
            for node in ast.walk(ast.parse(text)):
                if not isinstance(node, ast.Call):
                    continue
                called = ast.unparse(node.func).rsplit(".", 1)[-1]
                given = {ast.unparse(a).rsplit(".", 1)[-1] for a in node.args}
                if called == "NotePart" or (called in core_insert and "NotePart" in given):
                    found.add(str(path.relative_to(_ROOT)))
    assert found == {_INSERTS}
