"""Migration 0111: a handoff written before it is attributed to its task where
the records of its writing say whose it is, and to nobody where they do not
(task 210eddd0).

Run against real rows: the statement the migration executes, on handoffs
planted as they stood before it, with no task named anywhere.

Observed failing on 2026-12-21 on b1469025, whose backfill read the links of
today: the handoff of a task unlinked since went to the task left. On
2f167276: the other task purged before the write, the first part with no row,
and the handoff in the bin. On c911fcea: the first part edited into a handoff,
whose edit hid that it had no creation row. On 8b735222: the part written
again while its note was linked to a second task, which went to the first.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import uuid
from pathlib import Path
from types import ModuleType

import sqlalchemy as sa
from sqlalchemy import func, select, update
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _Org,
    _org,
    as_owner,
)
from tests_helpers import handoff_body

from mycelium_core.errors import ConflictError
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.note_link import NoteTaskLink
from mycelium_core.models.task import Task
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.work_handoff_basis import WorkHandoffBasis
from mycelium_core.services import candidates as candidates_svc
from mycelium_core.services import entity_revisions as revisions_svc
from mycelium_core.services import handoff_form
from mycelium_core.services import note_links as note_links_svc
from mycelium_core.services import note_parts as parts_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import trash as trash_svc
from mycelium_core.services import work_handoff as handoff_svc

_ROOT = Path(__file__).resolve().parents[2]


def _migration() -> ModuleType:
    path = next((_ROOT / "core" / "migrations" / "versions").glob("0111_*.py"))
    spec = importlib.util.spec_from_file_location("m0111", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def _note(o: _Org, *task_ids: uuid.UUID) -> uuid.UUID:
    async with o.session(PERSON) as s:
        note = await notes_svc.create_note_for_task(
            s, org_id=o.org, actor_id=o.user, task_id=task_ids[0], title="design"
        )
        for task_id in task_ids[1:]:
            await note_links_svc.ensure_artifact_link(
                s, org_id=o.org, actor_id=o.user, note_id=note.id, task_id=task_id
            )
        return note.id


def _unrecorded(part_id: uuid.UUID) -> None:
    """The part as the version before the migration left it: no row says that
    it became a handoff, or whose."""
    as_owner(
        sa.delete(ActivityLog).where(
            ActivityLog.entity_id == part_id, ActivityLog.action == "handoff"
        )
    )


async def _planted(o: _Org, note_id: uuid.UUID, worker: uuid.UUID) -> uuid.UUID:
    """A handoff as ``write`` left it before the migration: a part created
    under the worker, its basis, and the row of its creation."""
    async with o.session(AGENT, worker=worker) as s:
        part = await parts_svc.create_part(
            s,
            org_id=o.org,
            actor_id=o.user,
            note_id=note_id,
            body=handoff_form.compose(
                handoff_form.HandoffIn.model_validate(handoff_body("planted"))
            ),
        )
    as_owner(
        sa.insert(WorkHandoffBasis).values(
            id=uuid.uuid4(),
            org_id=o.org,
            part_id=part.id,
            note_revision_id=uuid.uuid4(),
        )
    )
    _unrecorded(part.id)
    return part.id


async def _working(o: _Org, worker: uuid.UUID) -> uuid.UUID:
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, worker)
    return task_id


async def _read(o: _Org, task_id: uuid.UUID) -> uuid.UUID | None:
    async with o.session(PERSON) as s:
        found = await handoff_svc.latest(s, org_id=o.org, task_id=task_id)
    return None if found is None else found.part_id


async def _unlink(o: _Org, note_id: uuid.UUID, task_id: uuid.UUID) -> None:
    async with o.session(PERSON) as s:
        assert await note_links_svc.unlink_note_task(
            s, org_id=o.org, actor_id=o.user, note_id=note_id, task_id=task_id, kind="artifact"
        )


def _backfill() -> None:
    as_owner(sa.text(_migration().BACKFILL))


async def test_the_backfill_attributes_what_the_records_say_and_nothing_else() -> None:
    o = await _org()
    # A note of one task: that task's.
    alone_worker = await o.worker("alone")
    alone = await _working(o, alone_worker)
    in_own = await _planted(o, await _note(o, alone), alone_worker)

    # A note two tasks share, written by a worker holding one of them.
    one_worker = await o.worker("one")
    held = await _working(o, one_worker)
    other = await o.task()
    by_lease = await _planted(o, await _note(o, held, other), one_worker)

    # A note two tasks share, written by a worker holding both, as in the
    # production case: nothing recorded says which it is.
    both_worker = await o.worker("both")
    first, second = await _working(o, both_worker), await _working(o, both_worker)
    shared = await _note(o, first, second)
    for _ in range(2):
        await _planted(o, shared, both_worker)

    _backfill()

    assert await _read(o, alone) == in_own
    assert (await _read(o, held), await _read(o, other)) == (by_lease, None)
    assert (await _read(o, first), await _read(o, second)) == (None, None)


async def test_the_backfill_reads_the_links_of_the_write_and_not_todays() -> None:
    o = await _org()
    worker = await o.worker("w")
    # Shared at the write, unlinked since from the task its writer held.
    held, left = await _working(o, worker), await o.task()
    shared = await _note(o, held, left)
    await _planted(o, shared, worker)
    await _unlink(o, shared, held)
    # Of one task at the write, linked to another since, and to it alone now.
    alone, later = await _working(o, worker), await o.task()
    note_id = await _note(o, alone)
    part = await _planted(o, note_id, worker)
    async with o.session(PERSON) as s:
        await note_links_svc.ensure_artifact_link(
            s, org_id=o.org, actor_id=o.user, note_id=note_id, task_id=later
        )
    await _unlink(o, note_id, alone)

    _backfill()

    assert (await _read(o, left), await _read(o, later)) == (None, None)
    # Linked back, it is again the handoff of the task it was written for.
    async with o.session(PERSON) as s:
        await note_links_svc.ensure_artifact_link(
            s, org_id=o.org, actor_id=o.user, note_id=note_id, task_id=alone
        )
    assert (await _read(o, alone), await _read(o, later)) == (part, None)


async def test_the_backfill_does_not_guess_where_a_record_went_with_its_task() -> None:
    """The writer held both tasks of the note; one is purged, its lease with
    it, and what is left looks as if the writer held the other alone."""
    o = await _org()
    worker = await o.worker("w")
    purged, left = await _working(o, worker), await _working(o, worker)
    await _planted(o, await _note(o, purged, left), worker)
    as_owner(sa.delete(TaskLease).where(TaskLease.task_id == purged))
    as_owner(sa.delete(NoteTaskLink).where(NoteTaskLink.task_id == purged))
    as_owner(sa.delete(Task).where(Task.id == purged))
    _backfill()
    assert await _read(o, left) is None


async def test_the_backfill_adds_its_row_once() -> None:
    o = await _org()
    worker = await o.worker("w")
    old = await _planted(o, await _note(o, await _working(o, worker)), worker)
    async with o.session(AGENT, worker=worker) as s:
        new = await handoff_svc.write(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=await _working(o, worker),
            handoff=handoff_form.HandoffIn.model_validate(handoff_body("after")),
        )
    _backfill()
    _backfill()
    async with o.session(PERSON) as s:
        rows = (
            await s.execute(
                select(ActivityLog.entity_id, ActivityLog.actor_kind)
                .where(ActivityLog.action == "handoff")
                .order_by(ActivityLog.ts)
            )
        ).all()
    assert [tuple(r) for r in rows] == [(new.part_id, "mcp_token"), (old, "system")]


async def _empty_the_bin(o: _Org, task_id: uuid.UUID, *, then: bool = True) -> None:
    async with o.session(PERSON) as s:
        task = await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
        await tasks_svc.soft_delete_task(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, expected_version=task.version
        )
    if then:
        async with o.session(PERSON) as s:
            await trash_svc.empty_trash(s, org_id=o.org, actor_id=o.user)


async def test_a_task_purged_before_the_write_was_no_longer_linked() -> None:
    """The purge takes the link with it and logs no removal. What it does log
    is the task going to the bin and the bin emptied: when both came before
    the write, the note was of the other task alone. When the bin was emptied
    after it, the note was of both."""
    o = await _org()
    worker = await o.worker("w")
    gone = await o.task()
    alone = await _working(o, worker)
    note_id = await _note(o, alone, gone)
    await _empty_the_bin(o, gone)
    part = await _planted(o, note_id, worker)

    binned = await o.task()
    left = await _working(o, worker)
    shared = await _note(o, left, binned)
    await _empty_the_bin(o, binned, then=False)
    await _planted(o, shared, worker)
    await _empty_the_bin(o, await o.task())

    _backfill()

    assert await _read(o, alone) == part
    assert await _read(o, left) is None


async def _planted_as_text(o: _Org, note_id: uuid.UUID) -> uuid.UUID:
    """A first part as every version before this one left it: no row of its
    own, only the note's."""
    async with o.session(PERSON) as s:
        note = await notes_svc.get_note(s, org_id=o.org, note_id=note_id)
        await notes_svc.update_note(
            s,
            org_id=o.org,
            actor_id=o.user,
            note_id=note_id,
            expected_version=note.version,
            text=handoff_form.compose(handoff_form.HandoffIn.model_validate(handoff_body("text"))),
        )
    async with o.session(PERSON) as s:
        part_id = (await parts_svc.list_parts(s, org_id=o.org, note_id=note_id))[0].id
    _unrecorded(part_id)
    return part_id


async def test_a_first_part_with_no_row_is_dated_by_its_notes() -> None:
    """The row of the note written in the same transaction says when the part
    was, and so which task the note was then of."""
    o = await _org()
    alone, later = await o.task(), await o.task()
    note_id = await _note(o, alone)
    part = await _planted_as_text(o, note_id)
    async with o.session(PERSON) as s:
        await note_links_svc.ensure_artifact_link(
            s, org_id=o.org, actor_id=o.user, note_id=note_id, task_id=later
        )
    await _unlink(o, note_id, alone)
    one, two = await o.task(), await o.task()
    await _planted_as_text(o, await _note(o, one, two))

    _backfill()

    assert await _read(o, later) is None
    async with o.session(PERSON) as s:
        await note_links_svc.ensure_artifact_link(
            s, org_id=o.org, actor_id=o.user, note_id=note_id, task_id=alone
        )
    assert await _read(o, alone) == part
    assert (await _read(o, one), await _read(o, two)) == (None, None)


async def test_a_handoff_in_the_bin_is_attributed_too() -> None:
    """Put back after the migration, it is the handoff it was."""
    o = await _org()
    worker = await o.worker("w")
    task_id = await _working(o, worker)
    part = await _planted(o, await _note(o, task_id), worker)
    async with o.session(PERSON) as s:
        await parts_svc.trash_part(s, org_id=o.org, actor_id=o.user, part_id=part)
    _backfill()
    async with o.session(PERSON) as s:
        await parts_svc.restore_part(s, org_id=o.org, actor_id=o.user, part_id=part)
    assert await _read(o, task_id) == part


async def _link(o: _Org, note_id: uuid.UUID, task_id: uuid.UUID) -> None:
    async with o.session(PERSON) as s:
        await note_links_svc.ensure_artifact_link(
            s, org_id=o.org, actor_id=o.user, note_id=note_id, task_id=task_id
        )


async def _saved(o: _Org, *linked: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    """A note saved with an ordinary text: its first part has no row of its
    own, only the note's."""
    async with o.session(PERSON) as s:
        note = await notes_svc.create_note(
            s,
            org_id=o.org,
            actor_id=o.user,
            kind=NoteKind.text,
            text="what I am about to do",
            artifact_of=linked[0] if linked else None,
        )
        part = (await parts_svc.list_parts(s, org_id=o.org, note_id=note.id))[0]
        return note.id, part.id


async def _edited(o: _Org, part_id: uuid.UUID, body: str | None = None) -> None:
    """The part written again, into a handoff unless ``body`` is given."""
    async with o.session(PERSON) as s:
        part = await parts_svc.get_part(s, org_id=o.org, part_id=part_id)
        await parts_svc.update_part(
            s,
            org_id=o.org,
            actor_id=o.user,
            part_id=part_id,
            expected_version=part.version,
            body=body
            or handoff_form.compose(handoff_form.HandoffIn.model_validate(handoff_body("edited"))),
        )
    _unrecorded(part_id)


async def _told(o: _Org, task_id: uuid.UUID) -> handoff_svc.StrayHandoff | None:
    async with o.session(PERSON) as s:
        return await handoff_svc.of_no_task(s, org_id=o.org, task_id=task_id, since=None)


async def test_a_part_written_again_is_of_the_task_it_was_of_all_along() -> None:
    """The log does not say which write made it a handoff, and does not have
    to when they would all give the same answer. When they would not, it is
    nobody's and told."""
    o = await _org()
    # One task from the insert to the last write, and a second one after it.
    alone, after = await o.task(), await o.task()
    note_id, in_alone = await _saved(o, alone)
    await _edited(o, in_alone)
    await _link(o, note_id, after)
    # Linked between the insert and the edit.
    late = await o.task()
    late_note, late_part = await _saved(o)
    await _link(o, late_note, late)
    await _edited(o, late_part)
    # A second task linked between the two, still there or gone again.
    first, second = await o.task(), await o.task()
    both_note, both_part = await _saved(o, first)
    await _link(o, both_note, second)
    await _edited(o, both_part)
    kept, passing = await o.task(), await o.task()
    passed_note, passed_part = await _saved(o, kept)
    await _link(o, passed_note, passing)
    await _unlink(o, passed_note, passing)
    await _edited(o, passed_part)
    # Its own link gone for a while in between.
    gap = await o.task()
    gap_note, gap_part = await _saved(o, gap)
    await _unlink(o, gap_note, gap)
    await _link(o, gap_note, gap)
    await _edited(o, gap_part)

    _backfill()

    assert (await _read(o, alone), await _read(o, after)) == (in_alone, None)
    for tasks, note, part in (
        ((late,), late_note, late_part),
        ((first, second), both_note, both_part),
        ((kept,), passed_note, passed_part),
        ((gap,), gap_note, gap_part),
    ):
        for task_id in tasks:
            assert await _read(o, task_id) is None
            assert await _told(o, task_id) == handoff_svc.StrayHandoff(note_id=note, part_id=part)


async def test_a_handoff_corrected_and_then_put_in_the_bin_is_weighed_until_there() -> None:
    o = await _org()
    worker = await o.worker("w")
    alone, first, second = await _working(o, worker), await _working(o, worker), await o.task()
    of_one = await _planted(o, await _note(o, alone), worker)
    shared = await _note(o, first)
    of_two = await _planted(o, shared, worker)
    await _link(o, shared, second)
    for part in (of_one, of_two):
        await _edited(o, part)
        async with o.session(PERSON) as s:
            await parts_svc.trash_part(s, org_id=o.org, actor_id=o.user, part_id=part)
    _backfill()
    for part in (of_one, of_two):
        async with o.session(PERSON) as s:
            await parts_svc.restore_part(s, org_id=o.org, actor_id=o.user, part_id=part)
    assert await _read(o, alone) == of_one
    assert (await _read(o, first), await _read(o, second)) == (None, None)


async def test_a_part_of_a_note_put_back_to_a_revision_is_not_dated() -> None:
    o = await _org()
    worker = await o.worker("w")
    task_id = await _working(o, worker)
    note_id = await _note(o, task_id)
    part = await _planted(o, note_id, worker)
    async with o.session(PERSON) as s:
        revision = (
            await revisions_svc.list_revisions(
                s, entity_kind=revisions_svc.ENTITY_KIND_NOTE, entity_id=note_id, limit=1
            )
        )[0]
        note = await notes_svc.get_note(s, org_id=o.org, note_id=note_id)
        await notes_svc.restore_revision(
            s,
            org_id=o.org,
            actor_id=o.user,
            note_id=note_id,
            revision_id=revision.id,
            expected_version=note.version,
        )
    _unrecorded(part)
    _backfill()
    assert await _read(o, task_id) is None
    assert await _told(o, task_id) == handoff_svc.StrayHandoff(note_id=note_id, part_id=part)


async def test_an_attributed_handoff_keeps_the_worker_and_the_round_of_its_insert() -> None:
    """The row is the system's and of the day of the upgrade: whoever wrote
    the handoff can still leave with it, and only in the round it is of."""
    o = await _org()
    worker, other = await o.worker("w"), await o.worker("other")
    task_id = await _working(o, worker)
    await _planted(o, await _note(o, task_id), worker)
    _backfill()
    async with o.session(PERSON) as s:
        found = await handoff_svc.latest(s, org_id=o.org, task_id=task_id)
    assert found is not None
    assert (found.worker_id, found.this_round) == (worker, True)

    async def may_leave(who: uuid.UUID) -> bool:
        async with o.session(AGENT, worker=who) as s:
            try:
                await handoff_svc.assert_written(s, org_id=o.org, task_id=task_id, worker_id=who)
            except ConflictError:
                return False
            return True

    assert (await may_leave(worker), await may_leave(other)) == (True, False)
    await o.move(PERSON, task_id, "closed")
    await o.move(PERSON, task_id, "working")
    assert await may_leave(worker) is False


async def _candidates(o: _Org) -> tuple[list[dict[str, object]], set[object]]:
    """All the garden proposes, and the notes it proposes to distill."""
    async with o.session(PERSON) as s:
        found = await candidates_svc.list_distillation_candidates(s, org_id=o.org)
    everything = found["nodes"] + found["edges"]
    return everything, {str(n["note_ids"]) for n in found["nodes"] if n["kind"] == "distill"}


async def test_the_backfill_leaves_the_gardens_candidates_as_they_were() -> None:
    """The rows it adds are about parts of notes nobody touched. An archived
    note aged past the quiet window stays a candidate for distillation, and
    one touched today does not become one.

    Observed failing on 2026-12-21 with the rows written as a person's
    ``create`` instead of the system's ``handoff``: the aged note was no
    longer a candidate."""
    o = await _org()
    task_id = await o.task()
    aged: list[tuple[uuid.UUID, uuid.UUID]] = []
    for days in (200, 0):
        async with o.session(PERSON) as s:
            note = await notes_svc.create_note(
                s,
                org_id=o.org,
                actor_id=o.user,
                kind=NoteKind.text,
                text=handoff_form.compose(
                    handoff_form.HandoffIn.model_validate(handoff_body("aged"))
                ),
                artifact_of=task_id,
            )
            note.is_archived = True
            await s.flush()
            part = (await parts_svc.list_parts(s, org_id=o.org, note_id=note.id))[0]
            aged.append((note.id, part.id))
        _unrecorded(part.id)
        # An open task keeps its note alive whatever its age.
        await _unlink(o, note.id, task_id)
        if days:
            as_owner(
                update(Note)
                .where(Note.id == note.id)
                .values(created_at=func.now() - dt.timedelta(days=days))
            )
    (old_note, old_part), (_, fresh_part) = aged

    before, distill = await _candidates(o)
    assert distill == {str([str(old_note)])}
    _backfill()
    assert await _candidates(o) == (before, distill)

    async with o.session(PERSON) as s:
        added = (
            await s.execute(select(ActivityLog.entity_id).where(ActivityLog.action == "handoff"))
        ).scalars()
        assert set(added) == {old_part, fresh_part}
