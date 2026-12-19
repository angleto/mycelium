"""A lease lives as long as its worker, and a worker that lost one writes
nothing more on the task until it takes it again (task 648296e7, migration
0098; theory/Lease.sym, claim 2b: ``LOST_WRITE_REFUSED``,
``STALE_FENCE_WRITE_REFUSED``, ``HOLDER_WRITES``, ``NEVER_HELD_WRITES``).

The rule is in the database: the triggers of 0098 judge every write that
names a task as its context, whatever door it came through (the surfaces
are in ``api/tests/test_lease_lost_surfaces.py``). The tests here drive the
services, which is what every door calls.

An expiry is simulated, not waited out: the deadline is moved into the past
and the sweep ends the lease as ``expired``, which is what a worker silent
for its TTL meets.

Observed failing on 2026-12-15, database at 0098 on a disposable Postgres 16,
against four mutants of the change, each restored after its run: with the
refusal of a lost worker removed from ``task_write_lease_lost`` (``IF true``
in place of its condition), ten tests went red, the two of acceptance a and
b, the five writes of c, the take back by the owner, d with the lock and e;
with the row lock removed, d went red; with the push removed from
``agent_sessions.report``, e went red; with it removed from
``db._stamp_seen``, the call that keeps the lease alive and the budget cap
went red; with the stamp of ``touched_at`` removed from
``task_write_lease_lost``, the idle test went red.
"""

from __future__ import annotations

import datetime as dt
import os
import uuid
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from test_escalation import _budget_seconds  # type: ignore[import-not-found]
from test_lease_theory import _second_while_first_open  # type: ignore[import-not-found]
from test_verification_record import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _embedder,
    _Org,
    _org,
)
from tests_helpers import leave_handoff

from mycelium_core.db import admin_session, arm_lease_fence, tenant_session
from mycelium_core.errors import ConflictError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_session import Attention, SessionAgent
from mycelium_core.models.note import NoteKind
from mycelium_core.models.task_lease import LeaseRelease, TaskLease
from mycelium_core.services import agent_sessions as sessions_svc
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import note_links as links_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import task_checklist as checklist_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc

__all__ = ["_embedder"]

Write = Callable[[AsyncSession, _Org, uuid.UUID], Awaitable[Any]]


async def _working(o: _Org) -> uuid.UUID:
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    return task_id


async def _lose(o: _Org, task_id: uuid.UUID) -> None:
    """The holder falls silent for its TTL: the deadline passes and the
    sweep ends the lease as ``expired``."""
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(
            update(TaskLease)
            .where(TaskLease.task_id == task_id, TaskLease.released_at.is_(None))
            .values(expires_at=func.now() - dt.timedelta(seconds=1))
        )
    async with tenant_session(str(o.org), str(o.user), actor_kind="system") as s:
        await leases_svc.sweep_expired(s)


async def _live(o: _Org, task_id: uuid.UUID) -> TaskLease | None:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return await leases_svc.live_lease(s, task_id=task_id)


async def _comment(s: AsyncSession, o: _Org, task_id: uuid.UUID) -> Any:
    return await tasks_svc.add_comment(
        s, org_id=o.org, actor_id=o.user, task_id=task_id, body="still on it"
    )


async def _describe(s: AsyncSession, o: _Org, task_id: uuid.UUID) -> Any:
    version = (await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)).version
    return await tasks_svc.update_task(
        s,
        org_id=o.org,
        actor_id=o.user,
        task_id=task_id,
        expected_version=version,
        values={"description": "rewritten"},
    )


async def _check_item(s: AsyncSession, o: _Org, task_id: uuid.UUID) -> Any:
    return await checklist_svc.add_item(
        s, org_id=o.org, actor_id=o.user, task_id=task_id, text="one more step"
    )


async def _link_note(s: AsyncSession, o: _Org, task_id: uuid.UUID) -> Any:
    note = await notes_svc.create_note(
        s, org_id=o.org, actor_id=o.user, kind=NoteKind.text, title="n", text="n"
    )
    return await links_svc.ensure_artifact_link(
        s, org_id=o.org, actor_id=o.user, note_id=note.id, task_id=task_id
    )


async def _remember_for(s: AsyncSession, o: _Org, task_id: uuid.UUID) -> Any:
    return await memory_svc.write_blob(
        s,
        org_id=o.org,
        actor_id=o.user,
        project_id=None,
        text_body="what I learned on the task",
        operation_id=str(uuid.uuid4()),
        namespace="agent",
        sources=[("task", str(task_id))],
    )


WRITES: dict[str, Write] = {
    "comment": _comment,
    "description": _describe,
    "checklist": _check_item,
    "note_link": _link_note,
    "memory_from_task": _remember_for,
}


async def _write(o: _Org, worker: uuid.UUID | None, task_id: uuid.UUID, write: Write) -> Any:
    who = AGENT if worker is not None else PERSON
    async with o.session(who, worker) as s:  # type: ignore[attr-defined]
        return await write(s, o, task_id)


async def _refused(o: _Org, worker: uuid.UUID, task_id: uuid.UUID, write: Write) -> str:
    with pytest.raises(ConflictError) as exc:
        await _write(o, worker, task_id, write)
    assert exc.value.code == MessageCode.LEASE_FENCE_STALE
    return str(exc.value.params["holder"])


async def test_a_worker_that_lost_the_task_to_another_writes_nothing_on_it(
    _embedder: None,
) -> None:
    """Lease.sym, ``LOST_WRITE_REFUSED`` (acceptance a): A's lease expires,
    B takes the task, A's comment is refused and names B; B writes."""
    o = await _org()
    task_id = await _working(o)
    a, b = await o.worker("A"), await o.worker("B")
    await o.take(task_id, a)
    await _lose(o, task_id)
    await o.take(task_id, b)

    assert await _refused(o, a, task_id, _comment) == "B"
    await _write(o, b, task_id, _comment)


async def test_a_worker_that_lost_a_task_nobody_took_writes_again_once_it_takes_it(
    _embedder: None,
) -> None:
    """Lease.sym, ``LOST_WRITE_REFUSED`` and ``HOLDER_WRITES`` (acceptance
    b): refused while nobody holds the task, and admitted once A takes it
    again."""
    o = await _org()
    task_id = await _working(o)
    a = await o.worker("A")
    await o.take(task_id, a)
    await _lose(o, task_id)
    assert await _live(o, task_id) is None

    assert await _refused(o, a, task_id, _comment) == "nobody"
    await o.take(task_id, a)
    await _write(o, a, task_id, _comment)


@pytest.mark.parametrize("kind", sorted(WRITES))
async def test_every_write_naming_the_task_is_refused_to_the_worker_that_lost_it(
    _embedder: None, kind: str
) -> None:
    """Acceptance c: the description, the checklist, a note link and a
    memory with the task as its source, as the comment above; the holder
    writes each (``HOLDER_WRITES``)."""
    o = await _org()
    task_id = await _working(o)
    a, b = await o.worker("A"), await o.worker("B")
    await o.take(task_id, a)
    await _lose(o, task_id)
    await o.take(task_id, b)

    assert await _refused(o, a, task_id, WRITES[kind]) == "B"
    await _write(o, b, task_id, WRITES[kind])


async def test_the_same_memory_with_no_task_as_its_source_is_written(_embedder: None) -> None:
    """Acceptance c, the other half: a memory that names no task is no
    write on the task, and the worker that lost it writes it."""
    o = await _org()
    task_id = await _working(o)
    a = await o.worker("A")
    await o.take(task_id, a)
    await _lose(o, task_id)

    async with o.session(AGENT, a) as s:  # type: ignore[attr-defined]
        await memory_svc.write_blob(
            s,
            org_id=o.org,
            actor_id=o.user,
            project_id=None,
            text_body="a lesson for every task",
            operation_id=str(uuid.uuid4()),
            namespace="agent",
        )


async def test_who_never_held_the_task_or_gave_it_back_writes_as_before(
    _embedder: None,
) -> None:
    """Lease.sym, ``NEVER_HELD_WRITES`` (scope 5): a worker that never held
    the task, one that gave it back itself, and a person are not judged."""
    o = await _org()
    task_id = await _working(o)
    stranger, giver = await o.worker("stranger"), await o.worker("giver")
    await _write(o, stranger, task_id, _comment)

    await o.take(task_id, giver)
    async with o.session(AGENT, giver) as s:  # type: ignore[attr-defined]
        await leave_handoff(s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=giver)
        await leases_svc.release(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=LeaseRelease.explicit,
            worker_id=giver,
        )
    await _write(o, giver, task_id, _comment)

    a = await o.worker("A")
    await o.take(task_id, a)
    await _lose(o, task_id)
    await _write(o, None, task_id, _comment)


async def test_a_take_back_by_the_owner_counts_as_a_loss(_embedder: None) -> None:
    """``preempted`` is lost as ``expired`` is: the owner took the task back."""
    o = await _org()
    task_id = await _working(o)
    a = await o.worker("A")
    await o.take(task_id, a)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=task_id, preempt=True)

    assert await _refused(o, a, task_id, _comment) != "nobody"


async def test_a_write_from_an_earlier_possession_is_refused_in_a_later_one(
    _embedder: None,
) -> None:
    """Lease.sym, ``STALE_FENCE_WRITE_REFUSED`` (acceptance g, the ABA case):
    A loses the task, B takes it and gives it back, A takes it again; a write
    presenting A's first fence is refused, one presenting the live fence
    passes."""
    o = await _org()
    task_id = await _working(o)
    a, b = await o.worker("A"), await o.worker("B")
    await o.take(task_id, a)
    first = await _live(o, task_id)
    assert first is not None
    await _lose(o, task_id)
    await o.take(task_id, b)
    async with o.session(AGENT, b) as s:  # type: ignore[attr-defined]
        await leave_handoff(s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=b)
        await leases_svc.release(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=LeaseRelease.explicit,
            worker_id=b,
        )
    await o.take(task_id, a)
    now = await _live(o, task_id)
    assert now is not None and now.fence > first.fence

    with pytest.raises(ConflictError) as exc:
        async with o.session(AGENT, a) as s:  # type: ignore[attr-defined]
            await arm_lease_fence(s, first.fence)
            await _comment(s, o, task_id)
    assert exc.value.code == MessageCode.LEASE_FENCE_STALE
    assert exc.value.params["holder"] == "A"
    async with o.session(AGENT, a) as s:  # type: ignore[attr-defined]
        await arm_lease_fence(s, now.fence)
        await _comment(s, o, task_id)


_WITHOUT_THE_LOCK = "PERFORM 1 FROM tasks WHERE id = task FOR KEY SHARE;"


@pytest.fixture
def _owner_db() -> Iterator[sa.Engine]:
    """The schema owner, which alone may replace the function."""
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.mark.parametrize("locked", [True, False], ids=["with_the_lock", "without_the_lock"])
async def test_a_take_during_the_write_lets_the_write_commit_before_it_or_refuses_it(
    _embedder: None, _owner_db: sa.Engine, locked: bool
) -> None:
    """Acceptance d. A's lease is past its deadline and not yet swept, so A
    still holds it; B's take is in flight, holding the task's row, when A
    comments. With the lock taken before the lease is read, A's comment
    waits for B's take and is refused. Without it, measured here by removing
    the one line from the function for the length of the test, A's trigger
    reads its own lease as live and the comment commits after B's take."""
    o = await _org()
    task_id = await _working(o)
    a, b = await o.worker("A"), await o.worker("B")
    await o.take(task_id, a)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(
            update(TaskLease)
            .where(TaskLease.task_id == task_id, TaskLease.released_at.is_(None))
            .values(expires_at=func.now() - dt.timedelta(seconds=1))
        )
    original = ""
    if not locked:
        with _owner_db.begin() as c:
            original = c.execute(
                text("SELECT pg_get_functiondef('task_write_lease_lost(uuid)'::regprocedure)")
            ).scalar_one()
            assert _WITHOUT_THE_LOCK in original
            c.execute(text(original.replace(_WITHOUT_THE_LOCK, "")))
    try:

        async def take(s: AsyncSession) -> TaskLease:
            await workers_svc.declare(s, org_id=o.org, actor_id=o.user, worker_id=b)
            return await leases_svc.acquire(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=b
            )

        async def comment() -> Any:
            return await _write(o, a, task_id, _comment)

        taken, written = await _second_while_first_open(o, take, comment)
    finally:
        if original:
            with _owner_db.begin() as c:
                c.execute(text(original))
    assert isinstance(taken, TaskLease)
    if locked:
        assert isinstance(written, ConflictError), written
        assert written.code == MessageCode.LEASE_FENCE_STALE
    else:
        assert not isinstance(written, Exception), written
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            committed = (
                await s.execute(
                    text(
                        "SELECT count(*) FROM comments c JOIN task_leases l"
                        " ON l.task_id = c.task_id AND l.holder_worker_id = :b"
                        " WHERE c.task_id = :t AND c.created_at >= l.acquired_at"
                    ),
                    {"t": task_id, "b": b},
                )
            ).scalar_one()
        assert committed == 1


async def _expires_at(o: _Org, task_id: uuid.UUID) -> dt.datetime:
    lease = await _live(o, task_id)
    assert lease is not None
    return lease.expires_at


async def _deadline_in(o: _Org, task_id: uuid.UUID, seconds: int) -> None:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(
            update(TaskLease)
            .where(TaskLease.task_id == task_id, TaskLease.released_at.is_(None))
            .values(expires_at=func.now() + dt.timedelta(seconds=seconds))
        )


async def _time_passes(o: _Org, tasks: tuple[uuid.UUID, ...], *, seconds: int) -> None:
    """Every deadline on ``tasks`` comes ``seconds`` closer, as the clock
    moving on would bring it: what was pushed stays ahead, what was not
    passes."""
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(
            update(TaskLease)
            .where(TaskLease.task_id.in_(tasks), TaskLease.released_at.is_(None))
            .values(expires_at=TaskLease.expires_at - dt.timedelta(seconds=seconds))
        )


async def _db_now() -> dt.datetime:
    async with admin_session() as s:
        return (await s.execute(select(func.now()))).scalar_one()


async def test_a_call_of_the_worker_keeps_its_lease_alive(_embedder: None) -> None:
    """Scope 1: any call naming the worker pushes the deadline of what it
    holds to its TTL from now; a call naming another worker does not."""
    o = await _org()
    task_id = await _working(o)
    a, other = await o.worker("A"), await o.worker("other")
    await o.take(task_id, a)
    await _deadline_in(o, task_id, 5)

    async with o.session(AGENT, other) as s:  # type: ignore[attr-defined]
        await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
    assert await _expires_at(o, task_id) < await _db_now() + dt.timedelta(seconds=10)

    async with o.session(AGENT, a) as s:  # type: ignore[attr-defined]
        await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
    assert await _expires_at(o, task_id) > await _db_now() + dt.timedelta(minutes=30)


async def test_a_live_holder_that_stopped_writing_is_shown_idle_and_keeps_the_task(
    _embedder: None,
) -> None:
    """Scope 1, last clause: a lease held by a live worker that has not
    touched the task for long is shown to the person, not taken away. Its
    calls keep it alive; only a write on the task resets the idle clock."""
    o = await _org()
    task_id = await _working(o)
    a = await o.worker("A")
    await o.take(task_id, a)
    lease = await _live(o, task_id)
    assert lease is not None and lease.touched_at is None
    assert leases_svc.idle_since(lease) is None

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(
            update(TaskLease)
            .where(TaskLease.id == lease.id)
            .values(touched_at=func.now() - dt.timedelta(hours=2))
        )
    async with o.session(AGENT, a) as s:  # type: ignore[attr-defined]
        await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
    idle = await _live(o, task_id)
    assert idle is not None and idle.id == lease.id
    assert idle.expires_at > await _db_now() + dt.timedelta(minutes=30)
    since = leases_svc.idle_since(idle)
    assert since is not None and since == idle.touched_at

    await _write(o, a, task_id, _comment)
    touched = await _live(o, task_id)
    assert touched is not None and touched.touched_at is not None
    assert touched.touched_at > await _db_now() - dt.timedelta(minutes=1)
    assert leases_svc.idle_since(touched) is None

    # A person's write is not the holder's work on the task.
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(
            update(TaskLease)
            .where(TaskLease.id == lease.id)
            .values(touched_at=func.now() - dt.timedelta(hours=2))
        )
    await _write(o, None, task_id, _comment)
    still = await _live(o, task_id)
    assert still is not None and leases_svc.idle_since(still) is not None


async def _joined_worker(o: _Org, label: str) -> tuple[uuid.UUID, uuid.UUID]:
    """A worker opened inside a host session, as an agent host's is: the
    worker and the session it joined."""
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        row, key = await sessions_svc.open_session(
            s,
            org_id=o.org,
            actor_id=o.user,
            agent=SessionAgent.CLAUDE_CODE,
            host_ref=f"cc-{uuid.uuid4().hex[:8]}",
        )
        worker = await workers_svc.open_worker(
            s, org_id=o.org, actor_id=o.user, label=label, join_key=key
        )
    return worker.id, row.id


async def test_a_worker_quiet_past_its_ttl_keeps_the_lease_while_its_session_reports(
    _embedder: None,
) -> None:
    """Acceptance e: A calls nothing for longer than its TTL, but its session
    reports (the hooks): the lease is pushed, the sweep leaves it, and A
    writes. B, with no session, silent as long, loses its lease."""
    o = await _org()
    mine, theirs = await _working(o), await _working(o)
    a, sid = await _joined_worker(o, "A")
    b = await o.worker("B")
    await o.take(mine, a)
    await o.take(theirs, b)
    for task_id in (mine, theirs):
        await _deadline_in(o, task_id, 5)

    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await sessions_svc.report(
            s, org_id=o.org, actor_id=o.user, session_id=sid, attention=Attention.WORKING
        )
    await _time_passes(o, (mine, theirs), seconds=10)
    async with tenant_session(str(o.org), str(o.user), actor_kind="system") as s:
        swept = await leases_svc.sweep_expired(s)

    assert mine not in swept and theirs in swept
    assert await _expires_at(o, mine) > await _db_now() + dt.timedelta(minutes=30)
    await _write(o, a, mine, _comment)
    assert await _refused(o, b, theirs, _comment) == "nobody"


async def test_the_activity_does_not_push_a_lease_past_the_task_budget(
    _embedder: None,
) -> None:
    """Lease.sym, ``EXTEND_WITHIN_BUDGET``: the push is the renewal step
    LEXTEND with its grant capped inside the budget. A task with 600 seconds
    of budget, taken by a model, is pushed to at most its take plus 600,
    however long the TTL."""
    o = await _org()
    task_id = await _working(o)
    await _budget_seconds(o, task_id, 600)
    a = await o.worker("A")
    await o.take(task_id, a)
    await _deadline_in(o, task_id, 5)

    async with o.session(AGENT, a) as s:  # type: ignore[attr-defined]
        await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
    lease = await _live(o, task_id)
    assert lease is not None and lease.budget_spent_before == 0
    assert lease.expires_at <= lease.acquired_at + dt.timedelta(seconds=600)
    assert lease.expires_at > await _db_now() + dt.timedelta(seconds=60)
