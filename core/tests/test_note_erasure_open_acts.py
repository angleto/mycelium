"""An act on a distillation that is still open when the erasure of its source
judges it (task ffd568dd, docs/adr/0106).

The erasure leaves a distillation somebody worked on, and it learns that from
what is committed. A person who is told "saved" must find what they wrote, or
be told that there is nothing left to write on: both orders of the two
transactions are tried for every act the erasure counts. Which comes first is
decided by who waits for whom, read from ``pg_blocking_pids``, and by a stop
right after the judgement; no order rests on a sleep, so load changes nothing.

Seen failing on the code before, whose writers of a part and of a comment on
one locked the part and never the note:

- begun after the erasure looked: a part changed, appended to, prepended to,
  replaced in or deleted was committed with no error, and the note went;
  trashed, reordered, commented or with an edit suggested, the two waited for
  each other and the database ended one, in three cases the erasure;
- open when it looked: a part deleted was lost with the note, and the others
  ended in the same deadlock. A new part, a file and a checklist item were
  refused by their foreign key, as a fault.
"""

from __future__ import annotations

import ast
import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from _fake_attachment_store import FakeAttachmentStore
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _marker,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
)
from test_note_erasure_rule import (  # type: ignore[import-not-found]
    _distillation,
    _erase,
    _other,
    _part_of,
    _source,
)

import mycelium_core.services as services
from mycelium_core.attachment_store import set_attachment_store_override
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import DomainError, NotFoundError
from mycelium_core.models.note import Note
from mycelium_core.services import (
    annotations,
    attachments,
    note_erasure,
    note_lineage,
    note_parts,
    notes,
    task_checklist,
    trash,
)

Ids = tuple[uuid.UUID, uuid.UUID]


def _on_the_part(
    call: Callable[..., Awaitable[Any]], *, versioned: bool = True, **arguments: Any
) -> Callable[[Any, Ids, uuid.UUID], Awaitable[Any]]:
    async def act(s: Any, ids: Ids, note_id: uuid.UUID) -> None:
        part = await _part_of(s, note_id)
        at = {"expected_version": part.version} if versioned else {}
        await call(s, org_id=ids[0], actor_id=ids[1], part_id=part.id, **at, **arguments)

    return act


def _on_the_text(
    call: Callable[..., Awaitable[Any]], **arguments: Any
) -> Callable[[Any, Ids, uuid.UUID], Awaitable[Any]]:
    async def act(s: Any, ids: Ids, note_id: uuid.UUID) -> None:
        part = await _part_of(s, note_id)
        await call(
            s, org_id=ids[0], actor_id=ids[1], doc_kind="note_part", doc_id=part.id, **arguments
        )

    return act


def _on_the_note(
    call: Callable[..., Awaitable[Any]], **arguments: Any
) -> Callable[[Any, Ids, uuid.UUID], Awaitable[Any]]:
    async def act(s: Any, ids: Ids, note_id: uuid.UUID) -> None:
        await call(s, org_id=ids[0], actor_id=ids[1], note_id=note_id, **arguments)

    return act


async def _title(s: Any, ids: Ids, note_id: uuid.UUID) -> None:
    note = await notes.get_note(s, org_id=ids[0], note_id=note_id)
    await _on_the_note(notes.update_note, expected_version=note.version, title="mine")(
        s, ids, note_id
    )


async def _reorder(s: Any, ids: Ids, note_id: uuid.UUID) -> None:
    part = await _part_of(s, note_id)
    await _on_the_note(note_parts.reorder_parts, part_ids=[part.id])(s, ids, note_id)


async def _merge(s: Any, ids: Ids, note_id: uuid.UUID) -> None:
    await note_parts.merge_notes(
        s,
        org_id=ids[0],
        actor_id=ids[1],
        source_note_id=await _other(ids, "mine"),
        target_note_id=note_id,
    )


async def _stream(s: Any, ids: Ids, note_id: uuid.UUID) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        yield b"mine"

    fake = FakeAttachmentStore()
    set_attachment_store_override(lambda: fake)
    try:
        await _on_the_note(
            attachments.stream_attachment,
            filename="scan.txt",
            mime_type="text/plain",
            chunks=chunks(),
        )(s, ids, note_id)
    finally:
        set_attachment_store_override(None)


#: Every act that makes the erasure leave the note, by the function that does it.
_ACTS: dict[str, Callable[[Any, Ids, uuid.UUID], Awaitable[Any]]] = {
    "note_parts.update_part": _on_the_part(note_parts.update_part, body="my own reading"),
    "note_parts.append_to_part": _on_the_part(note_parts.append_to_part, chunk=" and mine"),
    "note_parts.prepend_to_part": _on_the_part(note_parts.prepend_to_part, text="mine, "),
    "note_parts.replace_in_part": _on_the_part(
        note_parts.replace_in_part, find="distilled", replace="read again"
    ),
    "note_parts.trash_part": _on_the_part(note_parts.trash_part, versioned=False),
    "note_parts.delete_part": _on_the_part(note_parts.delete_part, versioned=False),
    "note_parts.create_part": _on_the_note(note_parts.create_part, body="my own part"),
    "note_parts.reorder_parts": _reorder,
    "note_parts.merge_notes": _merge,
    "notes._note_set": _title,
    "annotations.create_comment": _on_the_text(annotations.create_comment, body="I disagree"),
    "annotations.propose_suggestion": _on_the_text(
        annotations.propose_suggestion, original_text="distilled", proposed_text="read again"
    ),
    "attachments.add_attachment": _on_the_note(
        attachments.add_attachment, filename="scan.txt", mime_type="text/plain", data=b"mine"
    ),
    "attachments.stream_attachment": _stream,
    "task_checklist.add_item": _on_the_note(task_checklist.add_item, text="call the lawyer"),
}

#: Counted too, and never the first act on a distillation, each for a reason.
_NOT_THE_FIRST = {
    "note_parts.restore_part": "a part in the bin was put there by an act",
    "notes.append_message": "a distillation is not a conversation",
    "notes.transcribe": "a distillation has no recording",
    "notes._restore_parts": "part of a restore, which writes the note's own row first",
    "note_part_rows._record_handoff": "written with the text, by one of the writers here",
}


async def _waited_for(pid: int) -> bool:
    async with admin_session() as s:
        found = await s.execute(
            sa.text("SELECT 1 FROM pg_stat_activity WHERE :p = ANY(pg_blocking_pids(pid)) LIMIT 1"),
            {"p": pid},
        )
        return found.first() is not None


async def _ends_or_waits(work: asyncio.Task[Any], pid: int) -> None:
    """Until ``work`` has ended or waits for the backend ``pid``."""
    for _ in range(3000):
        if work.done() or await _waited_for(pid):
            return
        await asyncio.sleep(0.02)
    pytest.fail("the other transaction neither ended nor waited")


async def _backend(s: Any) -> int:
    return int((await s.execute(sa.text("SELECT pg_backend_pid()"))).scalar_one())


async def _is_there(ids: Ids, note_id: uuid.UUID) -> bool:
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        return await s.get(Note, note_id) is not None


async def _in_the_bin(ids: Ids, note_id: uuid.UUID) -> None:
    async with _person(*ids) as s:
        note = await notes.get_note(s, org_id=ids[0], note_id=note_id)
        await notes.soft_delete_note(
            s, org_id=ids[0], actor_id=ids[1], note_id=note_id, expected_version=note.version
        )


@pytest.mark.parametrize("name", _ACTS)
async def test_an_act_open_when_the_erasure_looks_is_found_by_it(name: str) -> None:
    ids, m = await _org(), _marker()
    source = await _source(ids, m)
    _, note_id = await _distillation(ids, source, m)
    async with _person(*ids) as s:
        await _ACTS[name](s, ids, note_id)
        await s.flush()
        erasing = asyncio.create_task(_erase(ids, source))
        await _ends_or_waits(erasing, await _backend(s))
        assert not erasing.done(), "the erasure did not wait for the act"
    done = await erasing
    assert await _is_there(ids, note_id)
    assert note_id not in done.note_ids


@pytest.mark.parametrize("name", _ACTS)
async def test_an_act_begun_after_the_erasure_looked_is_refused(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids, m = await _org(), _marker()
    source = await _source(ids, m)
    _, note_id = await _distillation(ids, source, m)
    judged, go_on = asyncio.Event(), asyncio.Event()
    backend = 0
    look = note_erasure._untouched

    async def look_and_stop(s: Any, about: uuid.UUID) -> bool:
        nonlocal backend
        said = await look(s, about)
        backend = await _backend(s)
        judged.set()
        await go_on.wait()
        return said

    monkeypatch.setattr(note_erasure, "_untouched", look_and_stop)

    async def act() -> None:
        async with _person(*ids) as s:
            await _ACTS[name](s, ids, note_id)

    erasing = asyncio.create_task(_erase(ids, source))
    await judged.wait()
    acting = asyncio.create_task(act())
    await _ends_or_waits(acting, backend)
    go_on.set()
    await asyncio.wait({acting, erasing})
    await erasing
    assert not await _is_there(ids, note_id)
    # With an answer of the domain, not with a fault.
    assert isinstance(acting.exception(), DomainError), acting.exception()


class _NotSaved(Exception):
    pass


async def test_an_act_that_is_undone_leaves_the_note_to_the_erasure() -> None:
    ids, m = await _org(), _marker()
    source = await _source(ids, m)
    _, note_id = await _distillation(ids, source, m)
    with pytest.raises(_NotSaved):
        async with _person(*ids) as s:
            await _ACTS["note_parts.update_part"](s, ids, note_id)
            erasing = asyncio.create_task(_erase(ids, source))
            await _ends_or_waits(erasing, await _backend(s))
            assert not erasing.done()
            raise _NotSaved
    assert note_id in (await erasing).note_ids
    assert not await _is_there(ids, note_id)


async def test_each_distillation_is_judged_after_its_own_open_act() -> None:
    """Two of one source and one of the first, which is in the bin: the two
    somebody is working on stay, the one in the bin goes."""
    ids, m = await _org(), _marker()
    source = await _source(ids, m)
    _, binned = await _distillation(ids, source, m)
    _, last = await _distillation(ids, binned, m)
    await _in_the_bin(ids, binned)
    _, mine = await _distillation(ids, source, m)
    async with _person(*ids) as a, _person(*ids) as b:
        await _ACTS["note_parts.update_part"](a, ids, mine)
        await _ACTS["annotations.create_comment"](b, ids, last)
        erasing = asyncio.create_task(_erase(ids, source))
        await _ends_or_waits(erasing, await _backend(a))
        assert not erasing.done()
    assert set((await erasing).note_ids) == {source, binned}
    assert [await _is_there(ids, n) for n in (mine, binned, last)] == [True, False, True]


async def test_two_erasures_at_once_end_and_leave_the_edited_note() -> None:
    ids, m = await _org(), _marker()
    source = await _source(ids, m)
    _, note_id = await _distillation(ids, source, m)
    async with _person(*ids) as s:
        await _ACTS["note_parts.update_part"](s, ids, note_id)
        both = [asyncio.create_task(_erase(ids, source)) for _ in range(2)]
        await _ends_or_waits(both[0], await _backend(s))
    said = await asyncio.gather(*both, return_exceptions=True)
    refused = [r for r in said if isinstance(r, BaseException)]
    assert len(refused) == 1 and isinstance(refused[0], NotFoundError), said
    assert await _is_there(ids, note_id)


# --- what the lock of the note costs -------------------------------------------


async def test_two_people_write_in_one_note_without_waiting() -> None:
    """The lock is shared: while one part is being written, a part is added and
    written, the title changed and a comment made."""
    ids, m = await _org(), _marker()
    note_id = await _source(ids, m)
    added: list[Any] = []

    async def a_new_part(s: Any) -> None:
        added.append(
            await note_parts.create_part(
                s, org_id=ids[0], actor_id=ids[1], note_id=note_id, body="a second part"
            )
        )

    async def that_part(s: Any) -> None:
        await note_parts.update_part(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            part_id=added[0].id,
            expected_version=added[0].version,
            body="written meanwhile",
        )

    async def a_comment(s: Any) -> None:
        await annotations.create_comment(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            doc_kind="note_part",
            doc_id=added[0].id,
            body="meanwhile",
        )

    async def the_title(s: Any) -> None:
        await _title(s, ids, note_id)

    async def saved(write: Callable[[Any], Awaitable[None]]) -> None:
        async with _person(*ids) as other:
            await write(other)

    async with _person(*ids) as s:
        await _ACTS["note_parts.update_part"](s, ids, note_id)
        pid = await _backend(s)
        for write in (a_new_part, that_part, a_comment, the_title):
            writing = asyncio.create_task(saved(write))
            await _ends_or_waits(writing, pid)
            assert writing.done(), write.__name__
            await writing


@pytest.mark.parametrize("name", _ACTS)
async def test_the_note_is_the_first_thing_an_act_locks(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So while it waits for the note it keeps nobody waiting, and nothing can
    wait for it in a circle. A lock of a row, like a write, gives the
    transaction an id: before the note is held there is none."""
    ids, m = await _org(), _marker()
    _, note_id = await _distillation(ids, await _source(ids, m), m)
    before: list[Any] = []

    def seen_by(hold: Callable[..., Awaitable[None]]) -> Callable[..., Awaitable[None]]:
        async def look(s: Any, *args: Any, **kwargs: Any) -> None:
            before.append(
                (await s.execute(sa.text("SELECT pg_current_xact_id_if_assigned()::text"))).scalar()
            )
            await hold(s, *args, **kwargs)

        return look

    for hold in ("hold_note", "hold_lineage"):
        monkeypatch.setattr(note_lineage, hold, seen_by(getattr(note_lineage, hold)))
    async with _person(*ids) as s:
        # As the application: a lock is judged by the policy of an update, and
        # a row the policy refuses is passed over in silence.
        exempt = "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
        assert not (await s.execute(sa.text(exempt))).scalar_one()
        await _ACTS[name](s, ids, note_id)
        after = await s.execute(sa.text("SELECT pg_current_xact_id_if_assigned()::text"))
        assert after.scalar() is not None
    assert before and before[0] is None


async def _to_the_bin_and_out(ids: Ids, note_id: uuid.UUID) -> None:
    await _in_the_bin(ids, note_id)
    async with _person(*ids) as s:
        await trash.empty_trash(s, org_id=ids[0], actor_id=ids[1])


async def _merged_away(ids: Ids, note_id: uuid.UUID) -> None:
    into = await _other(ids, "target")
    async with _person(*ids) as s:
        await note_parts.merge_notes(
            s, org_id=ids[0], actor_id=ids[1], source_note_id=note_id, target_note_id=into
        )


async def _read_by_a_generation(ids: Ids, note_id: uuid.UUID) -> None:
    async with _person(*ids) as s:
        await note_lineage.hold_lineage(s, [note_id])


@pytest.mark.parametrize("other", [_to_the_bin_and_out, _merged_away, _read_by_a_generation])
@pytest.mark.parametrize(
    "name", ["note_parts.update_part", "note_parts.trash_part", "annotations.create_comment"]
)
async def test_what_takes_the_note_too_ends_beside_an_open_act(
    name: str, other: Callable[[Ids, uuid.UUID], Awaitable[None]]
) -> None:
    ids, m = await _org(), _marker()
    _, note_id = await _distillation(ids, await _source(ids, m), m)
    async with _person(*ids) as s:
        await _ACTS[name](s, ids, note_id)
        taking = asyncio.create_task(other(ids, note_id))
        await _ends_or_waits(taking, await _backend(s))
    async with asyncio.timeout(60):
        await taking


def _writers() -> set[str]:
    """The functions that write something ``_untouched`` reads: a row of the
    activity log of a part, or of a note with one of its actions, and the rows
    of the other tables it asks."""
    found = set()
    for path in sorted(Path(services.__file__).parent.glob("*.py")):
        for fn in ast.walk(ast.parse(path.read_text())):
            if not isinstance(fn, ast.AsyncFunctionDef):
                continue
            for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call)):
                said = {
                    (k.arg or "").removeprefix("audit_"): ast.unparse(k.value).strip("'\"")
                    for k in call.keywords
                }
                name = ast.unparse(call.func)
                logs = said.get("entity") == "note_part" or (
                    # ``_note_set`` passes the action on to the log.
                    said.get("entity") == "note"
                    and said.get("action") in {*note_erasure._EDITS, "action"}
                )
                puts = name in {"Annotation", "NotePartTrash", "Attachment", "TaskChecklistItem"}
                if logs or puts:
                    found.add(f"{path.stem}.{fn.name}")
    return found


def test_every_act_the_erasure_counts_is_tried_here() -> None:
    assert _writers() == {*_ACTS, *_NOT_THE_FIRST}
