"""The record of whose handoff a note part is (``note_part_rows``, task
210eddd0, docs/adr/0125): the write paths that must leave it, the order the
records are read in, what a revision may bring back, and who must not notice
that they are there.

What the state of a part is after any order of events is
``test_handoff_part_states.py``; here are the cases with a name of their own.

Observed failing on 2026-12-21 on 8b735222: every way that gives the shape to
a part already there, the five flows, the two orders inside one transaction,
the purged part put back, and the search, which found the text of a part
written in two other modules. The tests that count the records fail there for
want of them; the one of a handoff put back after its note was passed on
passes, and holds what was already so.
"""

from __future__ import annotations

import ast
import asyncio
import datetime as dt
import hashlib
import re
import uuid
from collections.abc import Awaitable, Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from _fake_ai import FakeSTT
from _fake_embedder import FakeEmbedder
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _Org,
    _org,
    as_owner,
)
from tests_helpers import leave_handoff

from mycelium_core.ai_providers import TranscriptResult
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ConflictError
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.event_outbox import EventOutbox
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.note_part import NotePart
from mycelium_core.services import activity as activity_svc
from mycelium_core.services import attribution, billing, coactivity, note_history, note_touch
from mycelium_core.services import candidates as candidates_svc
from mycelium_core.services import entity_revisions as revisions_svc
from mycelium_core.services import note_links as note_links_svc
from mycelium_core.services import note_parts as parts_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import trash as trash_svc
from mycelium_core.services import work_handoff as handoff_svc
from mycelium_core.services.handoff_form import HandoffSection, parse

_ROOT = Path(__file__).resolve().parents[2]
_WRITER = "core/src/mycelium_core/services/note_part_rows.py"
_PLAN = "what I am about to do"


def _handoff(tag: str) -> str:
    return (
        f"## Done\n\n{tag}\n\n## Remaining\n\nthe rest\n\n## Decided\n\n-\n\n"
        "## Outside the hub\n\nnothing\n\n## Doubts\n\n-"
    )


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _note(o: _Org, *linked: uuid.UUID, plan: bool = False) -> uuid.UUID:
    """A note linked to the tasks, with one part of ordinary text if asked."""
    async with o.session(PERSON) as s:
        note = await notes_svc.create_note(
            s, org_id=o.org, actor_id=o.user, kind=NoteKind.text, title="t"
        )
        for task_id in linked:
            await _link_in(o, s, note.id, task_id)
        if plan:
            await parts_svc.create_part(
                s, org_id=o.org, actor_id=o.user, note_id=note.id, body=_PLAN
            )
        return note.id


async def _link_in(o: _Org, s: AsyncSession, note_id: uuid.UUID, task_id: uuid.UUID) -> None:
    await note_links_svc.ensure_artifact_link(
        s, org_id=o.org, actor_id=o.user, note_id=note_id, task_id=task_id
    )


async def _link(o: _Org, note_id: uuid.UUID, task_id: uuid.UUID) -> None:
    async with o.session(PERSON) as s:
        await _link_in(o, s, note_id, task_id)


async def _unlink(o: _Org, note_id: uuid.UUID, task_id: uuid.UUID) -> None:
    async with o.session(PERSON) as s:
        assert await note_links_svc.unlink_note_task(
            s, org_id=o.org, actor_id=o.user, note_id=note_id, task_id=task_id, kind="artifact"
        )


async def _parts(o: _Org, note_id: uuid.UUID) -> list[NotePart]:
    async with o.session(PERSON) as s:
        return await parts_svc.list_parts(s, org_id=o.org, note_id=note_id)


async def _set_body(
    o: _Org, part_id: uuid.UUID, body: str, worker: uuid.UUID | None = None
) -> None:
    async with o.session(PERSON if worker is None else AGENT, worker=worker) as s:
        part = await parts_svc.get_part(s, org_id=o.org, part_id=part_id)
        await parts_svc.update_part(
            s,
            org_id=o.org,
            actor_id=o.user,
            part_id=part_id,
            expected_version=part.version,
            body=body,
        )


async def _latest(o: _Org, task_id: uuid.UUID) -> handoff_svc.WorkHandoff | None:
    async with o.session(PERSON) as s:
        return await handoff_svc.latest(s, org_id=o.org, task_id=task_id)


async def _reads(o: _Org, task_id: uuid.UUID) -> uuid.UUID | None:
    found = await _latest(o, task_id)
    return None if found is None else found.part_id


async def _told(o: _Org, task_id: uuid.UUID) -> uuid.UUID | None:
    since = await _latest(o, task_id)
    async with o.session(PERSON) as s:
        stray = await handoff_svc.of_no_task(s, org_id=o.org, task_id=task_id, since=since)
    return None if stray is None else stray.part_id


async def _may_leave(o: _Org, task_id: uuid.UUID, worker: uuid.UUID) -> bool:
    async with o.session(AGENT, worker=worker) as s:
        try:
            await handoff_svc.assert_written(s, org_id=o.org, task_id=task_id, worker_id=worker)
        except ConflictError:
            return False
        return True


# --- every path that gives a text the shape ----------------------------------

_Way = Callable[[_Org, AsyncSession, uuid.UUID, NotePart | None, str], Awaitable[None]]


async def _update(o: _Org, s: AsyncSession, note_id: uuid.UUID, p: Any, text: str) -> None:
    await parts_svc.update_part(
        s, org_id=o.org, actor_id=o.user, part_id=p.id, expected_version=p.version, body=text
    )


async def _append(o: _Org, s: AsyncSession, note_id: uuid.UUID, p: Any, text: str) -> None:
    """In two chunks, as a long text is sent: the first gives no shape."""
    half = text.index("## Decided")
    for chunk, last in ((f"\n\n{text[:half]}", False), (text[half:], True)):
        p = await parts_svc.get_part(s, org_id=o.org, part_id=p.id)
        await parts_svc.append_to_part(
            s,
            org_id=o.org,
            actor_id=o.user,
            part_id=p.id,
            chunk=chunk,
            expected_version=p.version,
            is_last=last,
        )


async def _prepend(o: _Org, s: AsyncSession, note_id: uuid.UUID, p: Any, text: str) -> None:
    await parts_svc.prepend_to_part(
        s,
        org_id=o.org,
        actor_id=o.user,
        part_id=p.id,
        text=f"{text}\n\n",
        expected_version=p.version,
    )


async def _replace(o: _Org, s: AsyncSession, note_id: uuid.UUID, p: Any, text: str) -> None:
    await parts_svc.replace_in_part(
        s,
        org_id=o.org,
        actor_id=o.user,
        part_id=p.id,
        find=_PLAN,
        replace=text,
        expected_version=p.version,
    )


async def _patch(o: _Org, s: AsyncSession, note_id: uuid.UUID, p: Any, text: str) -> None:
    lines = text.split("\n")
    diff = f"@@ -1,1 +1,{len(lines) + 1} @@\n {p.body}\n" + "".join(f"+{x}\n" for x in lines)
    await parts_svc.apply_patch_to_part(
        s,
        org_id=o.org,
        actor_id=o.user,
        part_id=p.id,
        expected_version=p.version,
        patch=diff,
        base_sha256=hashlib.sha256(p.body.encode()).hexdigest(),
    )


async def _version(s: AsyncSession, note_id: uuid.UUID) -> int:
    return (await s.execute(select(Note.version).where(Note.id == note_id))).scalar_one()


async def _note_body(o: _Org, s: AsyncSession, note_id: uuid.UUID, p: Any, text: str) -> None:
    await notes_svc.update_note(
        s,
        org_id=o.org,
        actor_id=o.user,
        note_id=note_id,
        expected_version=await _version(s, note_id),
        text=text,
    )


async def _note_append(o: _Org, s: AsyncSession, note_id: uuid.UUID, p: Any, text: str) -> None:
    await notes_svc.append_to_note_field(
        s, org_id=o.org, actor_id=o.user, note_id=note_id, target="transcript", text=text
    )


async def _transcribe(o: _Org, s: AsyncSession, note_id: uuid.UUID, p: Any, text: str) -> None:
    class Dictated(FakeSTT):
        async def transcribe(self, **said: Any) -> TranscriptResult:
            return TranscriptResult(text=text, model_id=self.model_id, audio_seconds=30)

    await billing.grant_credits(s, org_id=o.org, actor_id=o.user, amount=Decimal(1000))
    for model in ("fake-stt", FakeEmbedder.model_id):
        await billing.upsert_rate_card(
            s,
            org_id=o.org,
            actor_id=o.user,
            model_id=model,
            provider="local",
            values={"credits_per_input": Decimal("0.001"), "credits_per_output": Decimal("0.001")},
        )
    await s.execute(
        update(Note)
        .where(Note.id == note_id)
        .values(kind=NoteKind.voice, audio_ref="s3://voice", audio_seconds=30)
    )
    await notes_svc.transcribe(
        s,
        org_id=o.org,
        actor_id=o.user,
        note_id=note_id,
        operation_id=uuid.uuid4().hex,
        stt=Dictated(),
    )


async def _add(o: _Org, s: AsyncSession, note_id: uuid.UUID, p: Any, text: str) -> None:
    await parts_svc.create_part(s, org_id=o.org, actor_id=o.user, note_id=note_id, body=text, ord=0)


_WAYS: dict[str, _Way] = {
    "update": _update,
    "append": _append,
    "prepend": _prepend,
    "replace": _replace,
    "patch": _patch,
    "note body": _note_body,
    "note append": _note_append,
    "transcribe": _transcribe,
    "add": _add,
}


@pytest.mark.parametrize("way", list(_WAYS))
async def test_every_way_to_give_a_text_the_shape_asks_the_links_of_that_moment(way: str) -> None:
    """The part was added for the first task. Its note is passed on to the
    second and the text becomes a handoff: the second's. In a note of both, it
    is nobody's, and both are told."""
    o = await _org()
    first, second = await o.task(), await o.task()
    passed, shared = await _note(o, first, plan=True), await _note(o, first, plan=True)
    await _link(o, passed, second)
    await _unlink(o, passed, first)
    await _link(o, shared, second)
    for note_id in (passed, shared):
        part = (await _parts(o, note_id))[0]
        async with o.session(PERSON) as s:
            await _WAYS[way](o, s, note_id, part, _handoff(way))
    [in_shared] = [p.id for p in await _parts(o, shared) if parse(p.body or "") is not None]
    assert await _reads(o, first) is None and await _told(o, first) == in_shared
    read = await _latest(o, second)
    assert read is not None and read.note_id == passed
    assert await _told(o, second) == in_shared


@pytest.mark.parametrize("into", ["empty", "new"])
@pytest.mark.parametrize("way", ["note body", "linked in the same call"])
async def test_a_first_part_born_a_handoff_is_of_its_notes_task(way: str, into: str) -> None:
    o = await _org()
    task_id = await o.task()
    async with o.session(PERSON) as s:
        if into == "new":
            note = await notes_svc.create_note_for_task(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, text=_handoff("t")
            )
        else:
            note = await notes_svc.create_note(
                s, org_id=o.org, actor_id=o.user, kind=NoteKind.text, title="t"
            )
            if way == "note body":
                await _link_in(o, s, note.id, task_id)
            await notes_svc.update_note(
                s,
                org_id=o.org,
                actor_id=o.user,
                note_id=note.id,
                expected_version=await _version(s, note.id),
                text=_handoff("t"),
                **({} if way == "note body" else {"task_id": task_id}),
            )
        note_id = note.id
    assert await _reads(o, task_id) == (await _parts(o, note_id))[0].id


# --- the five flows of the fourth check --------------------------------------


@pytest.mark.parametrize("workers", [1, 2])
async def test_the_flows_a_second_tasks_handoff_took_into_the_first(workers: int) -> None:
    o = await _org()
    one = await o.worker("one")
    two = one if workers == 1 else await o.worker("two")

    async def pair() -> tuple[uuid.UUID, uuid.UUID]:
        first, second = await o.task(), await o.task()
        for task_id, worker in ((first, one), (second, two)):
            await o.move(PERSON, task_id, "working")
            await o.take(AGENT, task_id, worker)
        return first, second

    async def added(note_id: uuid.UUID, body: str, worker: uuid.UUID | None) -> uuid.UUID:
        async with o.session(PERSON if worker is None else AGENT, worker=worker) as s:
            part = await parts_svc.create_part(
                s, org_id=o.org, actor_id=o.user, note_id=note_id, body=body
            )
            return part.id

    # A plan of the first's, edited into the second's handoff in a note of
    # both; by a worker, and by a person in a person's part.
    for editor in (two, None):
        first, second = await pair()
        note_id = await _note(o, first)
        plan = await added(note_id, _PLAN, None if editor is None else one)
        await _link(o, note_id, second)
        await _set_body(o, plan, _handoff("the second's"), editor)
        for task_id, worker in ((first, one), (second, two)):
            assert await _reads(o, task_id) is None
            assert await _told(o, task_id) == plan
            assert not await _may_leave(o, task_id, worker)

    # The first's own handoff, overwritten whole with the second's. The limit
    # docs/adr/0125 states: it stays the first's, and the second is not told.
    first, second = await pair()
    note_id = await _note(o, first)
    own = await added(note_id, _handoff("the first's"), one)
    await _link(o, note_id, second)
    await _set_body(o, own, _handoff("the second's"), two)
    read = await _latest(o, first)
    assert read is not None and read.part_id == own
    assert read.sections.text[HandoffSection.done] == "the second's"
    assert await _may_leave(o, first, one)
    assert (await _reads(o, second), await _told(o, second)) == (None, None)
    assert not await _may_leave(o, second, two)

    # The note passed on before the edit: the second's, and it can leave.
    first, second = await pair()
    note_id = await _note(o, first)
    plan = await added(note_id, _PLAN, one)
    await _link(o, note_id, second)
    await _unlink(o, note_id, first)
    await _set_body(o, plan, _handoff("the second's"), two)
    assert (await _reads(o, first), await _reads(o, second)) == (None, plan)
    assert not await _may_leave(o, first, one) and await _may_leave(o, second, two)

    # Both written with the tool.
    first, second = await pair()
    for task_id, worker in ((first, one), (second, two)):
        async with o.session(AGENT, worker=worker) as s:
            await leave_handoff(s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=worker)
        assert await _may_leave(o, task_id, worker) and await _told(o, task_id) is None
    assert await _reads(o, first) != await _reads(o, second)


# --- the order the records are read in ---------------------------------------


async def _rows(o: _Org, part_id: uuid.UUID) -> list[dict[str, Any]]:
    async with o.session(PERSON) as s:
        rows = (
            await s.execute(
                select(ActivityLog.diff).where(
                    ActivityLog.entity_id == part_id, ActivityLog.action == "handoff"
                )
            )
        ).scalars()
        return sorted((dict(r or {}) for r in rows), key=lambda r: r["n"])


async def test_the_last_of_two_writes_in_one_transaction_is_in_force() -> None:
    """One part, given the shape twice in one transaction, the task changed
    in between: both rows have the transaction's ``ts``."""
    o = await _org()
    first, second = await o.task(), await o.task()
    note_id = await _note(o, first, plan=True)
    part_id = (await _parts(o, note_id))[0].id
    async with o.session(PERSON) as s:
        for text in (_handoff("one"), _PLAN, _handoff("two")):
            part = await parts_svc.get_part(s, org_id=o.org, part_id=part_id)
            await _update(o, s, note_id, part, text)
            if text == _PLAN:
                await _link_in(o, s, note_id, second)
                await note_links_svc.unlink_note_task(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    note_id=note_id,
                    task_id=first,
                    kind="artifact",
                )
    assert [(r["n"], r["task_id"]) for r in await _rows(o, part_id)] == [
        (1, str(first)),
        (2, str(second)),
    ]
    assert (await _reads(o, first), await _reads(o, second)) == (None, part_id)


@pytest.mark.parametrize("last", [0, 1])
async def test_the_later_of_two_parts_written_in_one_transaction_is_read(last: int) -> None:
    """Two parts of one task, whose rows have one ``ts``: neither their place
    in the note nor their id says which was written last."""
    o = await _org()
    task_id = await o.task()
    note_id = await _note(o, task_id)
    async with o.session(PERSON) as s:
        for _ in range(2):
            await parts_svc.create_part(
                s, org_id=o.org, actor_id=o.user, note_id=note_id, body=_PLAN
            )
    parts = await _parts(o, note_id)
    async with o.session(PERSON) as s:
        for part in (parts[1 - last], parts[last]):
            await _update(o, s, note_id, part, _handoff(str(part.ord)))
        assert (
            await s.execute(
                select(func.count(sa.distinct(ActivityLog.ts))).where(
                    ActivityLog.action == "handoff"
                )
            )
        ).scalar_one() == 1
    assert await _reads(o, task_id) == parts[last].id


async def test_two_edits_at_once_leave_one_answer() -> None:
    """The second waits for the first, whose text it did not see: it finds a
    handoff there, and corrects it."""
    o = await _org()
    first, second = await o.task(), await o.task()
    note_id = await _note(o, first, plan=True)
    part_id = (await _parts(o, note_id))[0].id
    waiting = asyncio.Event()

    async def other() -> None:
        async with o.session(PERSON) as s:
            part = await parts_svc.get_part(s, org_id=o.org, part_id=part_id)
            waiting.set()
            await _update(o, s, note_id, part, _handoff("the other"))

    async with o.session(PERSON) as s:
        # The edit of the whole note does not raise the part's version, so
        # the version check does not refuse the one that waits.
        await _note_body(o, s, note_id, None, _handoff("the first"))
        racing = asyncio.create_task(other())
        await waiting.wait()
        await asyncio.sleep(0.3)
        assert not racing.done()
        await _link_in(o, s, note_id, second)
    await racing
    assert [r["task_id"] for r in await _rows(o, part_id)] == [str(first)]
    assert (await _parts(o, note_id))[0].body == _handoff("the other")


# --- what a revision brings back ---------------------------------------------


async def _shot(o: _Org, note_id: uuid.UUID, change: Callable[[Any], None] | None = None) -> Any:
    async with o.session(PERSON) as s:
        note = await notes_svc.get_note(s, org_id=o.org, note_id=note_id)
        snapshot = await revisions_svc.snapshot_note(s, note)
        if change is not None:
            change(snapshot)
        done = await revisions_svc.append(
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
        return done.revision_id


async def _put_back(
    o: _Org, note_id: uuid.UUID, revision_id: uuid.UUID, worker: uuid.UUID | None = None
) -> None:
    async with o.session(PERSON if worker is None else AGENT, worker=worker) as s:
        await notes_svc.restore_revision(
            s,
            org_id=o.org,
            actor_id=o.user,
            note_id=note_id,
            revision_id=revision_id,
            expected_version=await _version(s, note_id),
        )


async def _given(o: _Org, task_id: uuid.UUID, worker: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    note_id = await _note(o, task_id)
    async with o.session(AGENT, worker=worker) as s:
        part = await parts_svc.create_part(
            s, org_id=o.org, actor_id=o.user, note_id=note_id, body=_handoff("the first's")
        )
        return note_id, part.id


@pytest.mark.parametrize("gone", ["edited", "in the bin", "in a later revision"])
async def test_a_handoff_put_back_is_whose_it_was_and_not_the_linked_tasks(gone: str) -> None:
    o = await _org()
    first, second = await o.task(), await o.task()
    author, restorer = await o.worker("author"), await o.worker("restorer")
    note_id = await _note(o, first)
    bare = await _shot(o, note_id)
    async with o.session(AGENT, worker=author) as s:
        part_id = (
            await parts_svc.create_part(
                s, org_id=o.org, actor_id=o.user, note_id=note_id, body=_handoff("the first's")
            )
        ).id
    shot = await _shot(o, note_id)
    if gone == "edited":
        await _set_body(o, part_id, _PLAN)
    elif gone == "in the bin":
        async with o.session(PERSON) as s:
            await parts_svc.trash_part(s, org_id=o.org, actor_id=o.user, part_id=part_id)
    else:
        await _put_back(o, note_id, bare)
    assert await _reads(o, first) is None
    await _link(o, note_id, second)
    await _unlink(o, note_id, first)

    await _put_back(o, note_id, shot, restorer)

    assert (await _reads(o, second), await _told(o, second)) == (None, None)
    await _link(o, note_id, first)
    read = await _latest(o, first)
    assert read is not None and (read.part_id, read.worker_id) == (part_id, author)
    # Putting it back is not writing one.
    assert not await _may_leave(o, first, restorer)
    assert await _may_leave(o, first, author)


async def test_an_old_handoff_put_back_does_not_pass_a_newer_one() -> None:
    o = await _org()
    task_id, worker = await o.task(), await o.worker("w")
    note_id, old = await _given(o, task_id, worker)
    shot = await _shot(o, note_id)
    await _set_body(o, old, _PLAN)
    _, new = await _given(o, task_id, worker)
    before = await _latest(o, task_id)
    await _put_back(o, note_id, shot)
    assert len(await _rows(o, old)) == 2
    assert await _latest(o, task_id) == before
    assert before is not None and before.part_id == new
    # Without the newer one, the one put back is the last, of its own day.
    async with o.session(PERSON) as s:
        await parts_svc.trash_part(s, org_id=o.org, actor_id=o.user, part_id=new)
    read = await _latest(o, task_id)
    assert read is not None and read.part_id == old
    assert read.written_at < before.written_at


async def test_a_revision_that_changes_nothing_records_nothing() -> None:
    o = await _org()
    task_id = await o.task()
    note_id, part_id = await _given(o, task_id, await o.worker("w"))
    await _put_back(o, note_id, await _shot(o, note_id))
    # Nor one from before snapshots had the record, when the text is the same.
    await _put_back(
        o, note_id, await _shot(o, note_id, lambda snap: snap["parts"][0].pop("handoff"))
    )
    assert len(await _rows(o, part_id)) == 1
    assert await _reads(o, task_id) == part_id


async def _row_id(o: _Org, part_id: uuid.UUID) -> str:
    async with o.session(PERSON) as s:
        return str(
            (
                await s.execute(
                    select(ActivityLog.id).where(
                        ActivityLog.entity_id == part_id, ActivityLog.action == "handoff"
                    )
                )
            ).scalar_one()
        )


@pytest.mark.parametrize(
    "said", ["nothing", "null", "not an id", "another workspace's", "another part's", "an edit's"]
)
async def test_an_id_that_is_no_answer_of_the_part_gives_it_to_nobody(said: str) -> None:
    """A snapshot is a free mapping: an id in it is looked up as this part's
    own record in this workspace, and is otherwise no answer. The note is
    linked to one task alone, so asking the links would give it that one."""
    o, abroad = await _org(), await _org()
    task_id, worker = await o.task(), await o.worker("w")
    note_id, part_id = await _given(o, task_id, worker)
    _, other = await _given(o, task_id, worker)
    _, foreign = await _given(abroad, await abroad.task(), await abroad.worker("w"))
    async with o.session(PERSON) as s:
        created = (
            await s.execute(
                select(ActivityLog.id).where(
                    ActivityLog.entity_id == part_id, ActivityLog.action == "create"
                )
            )
        ).scalar_one()
    value = {
        "null": None,
        "not an id": "x",
        "another workspace's": await _row_id(abroad, foreign),
        "another part's": await _row_id(o, other),
        "an edit's": str(created),
    }

    def change(snapshot: Any) -> None:
        if said == "nothing":
            del snapshot["parts"][0]["handoff"]
        else:
            snapshot["parts"][0]["handoff"] = value[said]

    shot = await _shot(o, note_id, change)
    await _set_body(o, part_id, _PLAN)
    async with o.session(PERSON) as s:
        await parts_svc.trash_part(s, org_id=o.org, actor_id=o.user, part_id=other)
    await _put_back(o, note_id, shot)
    assert await _reads(o, task_id) is None
    assert await _told(o, task_id) == part_id


@pytest.mark.parametrize("purged", ["outright", "in the bin", "with the bin"])
async def test_a_purged_part_put_back_from_a_revision_is_nobodys(purged: str) -> None:
    o = await _org()
    task_id = await o.task()
    note_id, part_id = await _given(o, task_id, await o.worker("w"))
    shot = await _shot(o, note_id)
    async with o.session(PERSON) as s:
        if purged != "outright":
            await parts_svc.trash_part(s, org_id=o.org, actor_id=o.user, part_id=part_id)
        if purged != "with the bin":
            await parts_svc.delete_part(s, org_id=o.org, actor_id=o.user, part_id=part_id)
    if purged == "with the bin":
        async with o.session(PERSON) as s:
            await trash_svc.empty_trash(s, org_id=o.org, actor_id=o.user)
    await _put_back(o, note_id, shot)
    assert await _reads(o, task_id) is None and await _told(o, task_id) == part_id


# --- who must not notice -----------------------------------------------------


async def _readings(o: _Org, workers: list[uuid.UUID], notes: list[uuid.UUID]) -> dict[str, Any]:
    """What every reader of the log that counts, dates or shows its rows
    answers. The others ask for actions by name, none of them this one."""
    long_ago = dt.datetime(2020, 1, 1, tzinfo=dt.UTC)
    async with o.session(PERSON) as s:
        # First: the garden's candidates are drawn from its rows too.
        await coactivity.refresh_coactivity(s, org_id=o.org)
        touch = note_touch.last_touch_subquery(o.org)
        got: dict[str, Any] = {
            "touches": {r.note_id: r.touched_at for r in (await s.execute(select(touch))).all()},
            "clock": dict(
                (await s.execute(select(Note.id, note_touch.touched_at_of(o.org)))).tuples().all()
            ),
            "garden": await candidates_svc.list_distillation_candidates(s, org_id=o.org),
            "sessions": sorted(
                (w.worker_id, w.kind, w.entity_id, w.last_at)
                for w in await attribution.writes_by_workers(s, workers, long_ago)
            ),
            "watch": [
                (await activity_svc.watermark(s, org_id=o.org, scope=scope, since=long_ago)).changes
                for scope in activity_svc.WatchScope
            ],
            "history": [await note_history.note_history(s, org_id=o.org, note_id=n) for n in notes],
            "bus": (await s.execute(select(func.count()).select_from(EventOutbox))).scalar_one(),
        }
        got["together"] = sorted(
            map(
                tuple,
                (
                    await s.execute(
                        sa.text(
                            "SELECT note_a_id, note_b_id, session_count, last_coactive_at"
                            " FROM note_coactivity"
                        )
                    )
                ).all(),
            )
        )
    return got


async def test_no_reader_of_the_log_sees_the_record_as_an_act() -> None:
    """The row stands beside the one of the write it is about. Taken out of
    the log, it changes the answer of no reader; the edits' own rows, taken
    out the same way, change them, so the comparison can tell."""
    o = await _org()
    task_id = await o.task()
    one, two = await o.worker("one"), await o.worker("two")
    notes: list[uuid.UUID] = []
    # Aged, and born a handoff: its only rows are its creation's and the record.
    async with o.session(PERSON) as s:
        aged = await notes_svc.create_note(
            s, org_id=o.org, actor_id=o.user, kind=NoteKind.text, text=_handoff("aged")
        )
        aged.is_archived = True
        notes.append(aged.id)
    as_owner(
        update(Note)
        .where(Note.id == notes[0])
        .values(created_at=func.now() - dt.timedelta(days=200))
    )
    # Edited into one by a worker and by a person, put back, written.
    for worker in (one, two, None):
        note_id = await _note(o, task_id, plan=True)
        notes.append(note_id)
        part = (await _parts(o, note_id))[0]
        await _set_body(o, part.id, _handoff("t"), worker)
        shot = await _shot(o, note_id)
        await _set_body(o, part.id, _PLAN, worker)
        await _put_back(o, note_id, shot, worker)
    async with o.session(AGENT, worker=one) as s:
        await leave_handoff(s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=one)

    async with o.session(PERSON) as s:
        log = (await s.execute(select(ActivityLog))).scalars().all()
    records = [r for r in log if r.action == "handoff"]
    assert len(records) == 8
    for r in records:
        # The same caller, at the same instant, wrote the row it stands beside.
        assert any(
            (x.ts, x.actor_id, x.actor_kind, x.actor_subject_id, x.worker_id)
            == (r.ts, r.actor_id, r.actor_kind, r.actor_subject_id, r.worker_id)
            for x in log
            if x.action != "handoff" and x.entity in ("note", "note_part")
        )

    with_them = await _readings(o, [one, two], notes)
    aged_id = str(notes[0])
    assert any(aged_id in map(str, n["note_ids"]) for n in with_them["garden"]["nodes"])
    assert notes[0] not in with_them["touches"]
    as_owner(sa.delete(ActivityLog).where(ActivityLog.id.in_([r.id for r in records])))
    assert await _readings(o, [one, two], notes) == with_them

    as_owner(
        sa.delete(ActivityLog).where(
            ActivityLog.org_id == o.org,
            ActivityLog.action.in_(("update", "restore_revision", "create")),
            ActivityLog.entity.in_(("note", "note_part")),
        )
    )
    without = await _readings(o, [one, two], notes)
    for reader in ("touches", "clock", "history", "together"):
        assert without[reader] != with_them[reader], reader


# --- the one place -----------------------------------------------------------


def _writes(tree: ast.Module) -> Iterator[str]:
    """What in the module writes the text of a part, or a whole part."""
    of_parts = "NotePart" in ast.unparse(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if of_parts and isinstance(t, ast.Attribute) and t.attr == "body":
                    yield "sets a body"
        if not isinstance(node, ast.Call):
            continue
        called = ast.unparse(node.func).rsplit(".", 1)[-1]
        given = {ast.unparse(a).rsplit(".", 1)[-1] for a in node.args}
        if called == "NotePart":
            yield "builds a part"
        inserts = {"insert", "pg_insert", "bulk_insert_mappings", "bulk_save_objects"}
        if called in inserts and "NotePart" in given:
            yield "inserts a part"
        if called == "optimistic_update" and "NotePart" in given:
            yield "updates a part"
        if (
            called == "values"
            and "update(NotePart)" in ast.unparse(node.func)
            and any(k.arg in ("body", None) for k in node.keywords)
        ):
            yield "updates a body"


def test_the_text_of_a_part_is_written_in_one_place() -> None:
    """What makes the paths above all there are: a new one cannot write a
    part beside the module that keeps the record. ``scripts`` is left out: its
    evaluation of the ingest routing plants notes in a database of its own."""
    raw = re.compile(
        r"insert\s+into\s+(?:public\.)?note_part\b"
        r"|update\s+(?:only\s+)?(?:public\.)?note_part\b(?:\s+(?:as\s+)?\w+)?\s+set\b[^;]*?\bbody\s*=",
        re.IGNORECASE,
    )
    found: dict[str, set[str]] = {}
    for source in ("core/src", "api/src", "mcp/src", "worker", "cli/src"):
        files = [p for p in (_ROOT / source).rglob("*.py") if "/tests/" not in str(p)]
        assert files, source
        for path in files:
            text = path.read_text()
            wrote = set(_writes(ast.parse(text)))
            if raw.search(text):
                wrote.add("raw SQL")
            if wrote:
                found[str(path.relative_to(_ROOT))] = wrote
    assert found == {_WRITER: {"builds a part", "updates a part", "sets a body"}}
