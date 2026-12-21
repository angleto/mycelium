"""Migration 0110: a handoff written before it is attributed to its task where
the records of its writing say whose it is, and to nobody where they do not
(task 210eddd0).

Run against real rows: the statement the migration executes, on handoffs
planted as they stood before it, with no task named anywhere.

Observed failing on 2026-12-21 on b1469025, whose backfill read the links of
today: the handoff of a task unlinked since went to the task left.
"""

from __future__ import annotations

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

from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.note_link import NoteTaskLink
from mycelium_core.models.task import Task
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.work_handoff_basis import WorkHandoffBasis
from mycelium_core.services import note_links as note_links_svc
from mycelium_core.services import note_parts as parts_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import work_handoff as handoff_svc

_ROOT = Path(__file__).resolve().parents[2]


def _migration() -> ModuleType:
    path = next((_ROOT / "core" / "migrations" / "versions").glob("0110_*.py"))
    spec = importlib.util.spec_from_file_location("m0110", path)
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


async def _planted(o: _Org, note_id: uuid.UUID, worker: uuid.UUID) -> uuid.UUID:
    """A handoff as ``write`` left it before the migration: a part created
    under the worker, its basis, and a creation row that names no task."""
    async with o.session(AGENT, worker=worker) as s:
        part = await parts_svc.create_part(
            s,
            org_id=o.org,
            actor_id=o.user,
            note_id=note_id,
            body=handoff_svc.compose(handoff_svc.HandoffIn.model_validate(handoff_body("planted"))),
        )
    as_owner(
        sa.insert(WorkHandoffBasis).values(
            id=uuid.uuid4(),
            org_id=o.org,
            part_id=part.id,
            note_revision_id=uuid.uuid4(),
        )
    )
    as_owner(
        update(ActivityLog)
        .where(ActivityLog.entity_id == part.id)
        .values(diff=ActivityLog.diff.op("-")("task_id"))
    )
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
            handoff=handoff_svc.HandoffIn.model_validate(handoff_body("after")),
        )
    _backfill()
    _backfill()
    async with o.session(PERSON) as s:
        added = (
            await s.execute(
                select(ActivityLog.entity_id, func.count())
                .where(
                    ActivityLog.entity_id.in_([old, new.part_id]),
                    ActivityLog.action == "attribute",
                )
                .group_by(ActivityLog.entity_id)
            )
        ).all()
    assert [tuple(r) for r in added] == [(old, 1)]
