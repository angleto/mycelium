"""Migration 0110: a handoff written before it is attributed to its task where
what was recorded at the time says whose it is, and to nobody where it does
not (task 210eddd0).

Run against real rows: the statement the migration executes, on handoffs
planted as they stood before it, with no task recorded.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from types import ModuleType

import sqlalchemy as sa
from sqlalchemy import select, update
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _Org,
    _org,
    as_owner,
)
from tests_helpers import handoff_body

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
    under the worker, and its basis with no task."""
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
            task_id=None,
            note_revision_id=uuid.uuid4(),
        )
    )
    return part.id


async def _working(o: _Org, worker: uuid.UUID) -> uuid.UUID:
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, worker)
    return task_id


async def _recorded(o: _Org, part_id: uuid.UUID) -> uuid.UUID | None:
    async with o.session(PERSON) as s:
        return (
            await s.execute(
                select(WorkHandoffBasis.task_id).where(WorkHandoffBasis.part_id == part_id)
            )
        ).scalar_one()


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
    ambiguous = [await _planted(o, shared, both_worker) for _ in range(2)]

    as_owner(sa.text(_migration().BACKFILL))

    assert await _recorded(o, in_own) == alone
    assert await _recorded(o, by_lease) == held
    assert [await _recorded(o, p) for p in ambiguous] == [None, None]
    # Nobody's is read as no task's handoff, rather than as the last written.
    async with o.session(PERSON) as s:
        for task_id in (first, second):
            assert await handoff_svc.latest(s, org_id=o.org, task_id=task_id) is None


async def test_the_backfill_leaves_a_recorded_task_alone() -> None:
    o = await _org()
    worker = await o.worker("w")
    task_id = await _working(o, worker)
    part = await _planted(o, await _note(o, task_id), worker)
    elsewhere = await o.task()
    as_owner(
        update(WorkHandoffBasis).where(WorkHandoffBasis.part_id == part).values(task_id=elsewhere)
    )
    as_owner(sa.text(_migration().BACKFILL))
    assert await _recorded(o, part) == elsewhere
