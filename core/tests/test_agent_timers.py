"""An agent's time runs beside the person's (docs/adr/0083), against Postgres.

On 2.4 an agent starting a timer with default arguments stopped the person's:
its token's subject is the person, and the serial timer was found by user
alone. Here the person is a ``human_api`` session with no subject and an
agent is an ``mcp_token`` one, which is what the server sees of each. The
sweeps are driven by aging the rows, not by waiting.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import uuid
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import text

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import DomainError, ForbiddenError, NotFoundError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.agent_session import SessionAgent
from mycelium_core.models.time_entry import TimeEntry
from mycelium_core.services import agent_sessions as sessions_svc
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import time_tracking as tt
from mycelium_core.services.auth import signup


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


class _World:
    def __init__(self, org: uuid.UUID, user: uuid.UUID) -> None:
        self.org, self.user = org, user

    def person(self) -> Any:
        return tenant_session(str(self.org), str(self.user), actor_kind="human_api")

    def agent(self, token: str) -> Any:
        return tenant_session(
            str(self.org), str(self.user), actor_kind="mcp_token", actor_subject_id=token
        )

    async def task(self, title: str) -> uuid.UUID:
        async with self.person() as s:
            return (
                await tasks_svc.create_task(s, org_id=self.org, actor_id=self.user, title=title)
            ).id

    async def worker(self, token: str, key: str | None = None) -> uuid.UUID:
        async with self.agent(token) as s:
            w = await workers_svc.open_worker(s, org_id=self.org, actor_id=self.user, join_key=key)
            return w.id

    async def entry(self, entry_id: uuid.UUID) -> TimeEntry:
        async with self.person() as s:
            return await tt.get_entry(s, org_id=self.org, actor_id=self.user, entry_id=entry_id)

    async def sql(self, stmt: str, **params: Any) -> None:
        async with self.person() as s:
            await s.execute(text(stmt), params)


async def _world() -> _World:
    async with admin_session() as s:
        r = await signup(s, email=_email(), password="pw-strong-123", org_name="AGENT-TIME")
    return _World(r.org_id, r.user_id)


async def _start(w: _World, token: str | None, task: uuid.UUID, **kw: Any) -> TimeEntry:
    async with w.person() if token is None else w.agent(token) as s:
        return await tt.start_timer(s, org_id=w.org, actor_id=w.user, task_id=task, **kw)


def _ago(**kw: float) -> dt.datetime:
    return dt.datetime.now(dt.UTC) - dt.timedelta(**kw)


# ---------------------------------------------------------------------------
# Section 1: who runs serial
# ---------------------------------------------------------------------------


async def test_an_agents_start_leaves_the_persons_timer_running() -> None:
    w = await _world()
    task = await w.task("shared")
    token = str(uuid.uuid4())
    worker = await w.worker(token)
    mine = await _start(w, None, task)

    # The default call a model makes, on the very task the person times.
    theirs = await _start(w, token, task, parallel=False, worker_id=worker)

    assert (await w.entry(mine.id)).ended_at is None
    assert theirs.parallel is True
    assert theirs.worker_id == worker
    assert theirs.user_id == w.user  # billed for the person
    # And the person's own controls still find their own timer.
    async with w.person() as s:
        running = await tt.running_entries(s, org_id=w.org, actor_id=w.user, user_id=w.user)
        assert [e.id for e in running] == [mine.id]
        stopped = await tt.stop_timer(s, org_id=w.org, actor_id=w.user, task_id=task)
    assert stopped.id == mine.id
    assert (await w.entry(theirs.id)).ended_at is None


async def test_an_agent_without_a_worker_starts_no_timer() -> None:
    w = await _world()
    task = await w.task("t")
    with pytest.raises(UnprocessableError) as refused:
        await _start(w, str(uuid.uuid4()), task)
    assert refused.value.code is MessageCode.TIMER_WORKER_REQUIRED


async def test_an_agent_cannot_time_as_another_credentials_worker() -> None:
    w = await _world()
    task = await w.task("t")
    someone_elses = await w.worker(str(uuid.uuid4()))
    with pytest.raises(NotFoundError) as refused:
        await _start(w, str(uuid.uuid4()), task, worker_id=someone_elses)
    assert refused.value.code is MessageCode.WORKER_NOT_FOUND


async def test_a_persons_timer_belongs_to_no_worker() -> None:
    w = await _world()
    task = await w.task("t")
    worker = await w.worker(str(uuid.uuid4()))
    with pytest.raises(UnprocessableError) as refused:
        await _start(w, None, task, worker_id=worker)
    assert refused.value.code is MessageCode.TIMER_WORKER_NOT_A_PERSONS


async def test_an_agent_cannot_stop_the_persons_timer() -> None:
    w = await _world()
    task = await w.task("t")
    token = str(uuid.uuid4())
    worker = await w.worker(token)
    mine = await _start(w, None, task)
    async with w.agent(token) as s:
        for target in (None, task):
            with pytest.raises(DomainError) as refused:
                await tt.stop_timer(
                    s, org_id=w.org, actor_id=w.user, task_id=target, worker_id=worker
                )
            assert refused.value.code is MessageCode.NO_RUNNING_TIMER
    assert (await w.entry(mine.id)).ended_at is None


async def test_correcting_time_is_the_persons() -> None:
    w = await _world()
    task = await w.task("t")
    token = str(uuid.uuid4())
    worker = await w.worker(token)
    mine = await _start(w, None, task)
    theirs = await _start(w, token, task, worker_id=worker)
    for entry in (mine, theirs):  # not even its own
        async with w.agent(token) as s:
            calls = [
                tt.update_entry(
                    s,
                    org_id=w.org,
                    actor_id=w.user,
                    entry_id=entry.id,
                    expected_version=entry.version,
                    values={"started_at": _ago(hours=5)},
                ),
                tt.delete_entry(s, org_id=w.org, actor_id=w.user, entry_id=entry.id),
            ]
            for call in calls:
                with pytest.raises(ForbiddenError) as refused:
                    await call
                assert refused.value.code is MessageCode.AGENT_PERSON_ONLY
    assert (await w.entry(mine.id)).resumed_at is not None  # never paused


# ---------------------------------------------------------------------------
# Pausing: an agent's pause ends its entry, its resume starts the next one
# ---------------------------------------------------------------------------


async def _actions(w: _World, entry_id: uuid.UUID) -> list[str]:
    async with w.person() as s:
        rows = await s.execute(
            sa.select(ActivityLog.action)
            .where(ActivityLog.entity_id == entry_id)
            .order_by(ActivityLog.ts)
        )
        return [r[0] for r in rows]


async def test_an_agent_pauses_and_resumes_its_own_timer() -> None:
    w = await _world()
    task = await w.task("t")
    token = str(uuid.uuid4())
    worker = await w.worker(token)
    mine = await _start(w, None, task)
    first = await _start(w, token, task, worker_id=worker, memo="drafting", billable=False)

    async with w.agent(token) as s:
        paused = await tt.pause_timer(s, org_id=w.org, actor_id=w.user, worker_id=worker)
    assert paused.id == first.id
    assert paused.ended_at is not None  # ended, not held open
    assert paused.resumed_at is None
    assert paused.duration_seconds == paused.accumulated_seconds
    assert await _actions(w, first.id) == ["start", "pause"]

    async with w.agent(token) as s:  # a second pause answers the same entry
        again = await tt.pause_timer(
            s, org_id=w.org, actor_id=w.user, task_id=task, worker_id=worker
        )
    assert again.id == first.id
    assert again.version == paused.version

    async with w.agent(token) as s:
        resumed = await tt.resume_timer(s, org_id=w.org, actor_id=w.user, worker_id=worker)
    assert resumed.id != first.id
    assert resumed.ended_at is None and resumed.resumed_at == resumed.started_at
    assert resumed.worker_id == worker and resumed.parallel is True
    assert resumed.user_id == w.user
    assert (resumed.task_id, resumed.note_id, resumed.memo, resumed.billable) == (
        task,
        None,
        "drafting",
        False,
    )
    assert (resumed.rate_snapshot, resumed.currency) == (first.rate_snapshot, first.currency)
    assert await _actions(w, resumed.id) == ["resume"]

    async with w.agent(token) as s:  # a second resume answers the running entry
        again = await tt.resume_timer(
            s, org_id=w.org, actor_id=w.user, task_id=task, worker_id=worker
        )
    assert again.id == resumed.id

    person = await w.entry(mine.id)  # the person's timer never moved
    assert person.ended_at is None and person.resumed_at is not None
    assert person.version == mine.version


async def test_an_agent_resumes_the_task_it_names_and_stays_serial() -> None:
    w = await _world()
    a, b = await w.task("a"), await w.task("b")
    token = str(uuid.uuid4())
    worker = await w.worker(token)
    on_a = await _start(w, token, a, worker_id=worker)
    async with w.agent(token) as s:
        await tt.pause_timer(s, org_id=w.org, actor_id=w.user, worker_id=worker)
    on_b = await _start(w, token, b, worker_id=worker)
    async with w.agent(token) as s:
        back_on_a = await tt.resume_timer(
            s, org_id=w.org, actor_id=w.user, task_id=a, worker_id=worker
        )
    assert back_on_a.task_id == a and back_on_a.id != on_a.id
    assert (await w.entry(on_b.id)).ended_at is not None  # one running per worker


async def test_an_agent_without_a_worker_neither_pauses_nor_resumes() -> None:
    w = await _world()
    task = await w.task("t")
    token = str(uuid.uuid4())
    mine = await _start(w, None, task)
    async with w.agent(token) as s:
        for act in (tt.pause_timer, tt.resume_timer):
            for target in (None, task):
                with pytest.raises(UnprocessableError) as refused:
                    await act(s, org_id=w.org, actor_id=w.user, task_id=target)
                assert refused.value.code is MessageCode.TIMER_WORKER_REQUIRED
    assert (await w.entry(mine.id)).resumed_at is not None


async def test_an_agent_cannot_pause_or_resume_the_persons_timer() -> None:
    w = await _world()
    task = await w.task("t")
    token = str(uuid.uuid4())
    worker = await w.worker(token)  # it has never timed anything
    mine = await _start(w, None, task)
    async with w.agent(token) as s:
        for act in (tt.pause_timer, tt.resume_timer):
            for target in (None, task):
                with pytest.raises(DomainError) as refused:
                    await act(s, org_id=w.org, actor_id=w.user, task_id=target, worker_id=worker)
                assert refused.value.code is MessageCode.NO_RUNNING_TIMER
    async with w.person() as s:  # paused by the person, still not the agent's
        await tt.pause_timer(s, org_id=w.org, actor_id=w.user, task_id=task)
    async with w.agent(token) as s:
        with pytest.raises(DomainError) as refused:
            await tt.resume_timer(s, org_id=w.org, actor_id=w.user, task_id=task, worker_id=worker)
        assert refused.value.code is MessageCode.NO_RUNNING_TIMER
    person = await w.entry(mine.id)
    assert person.ended_at is None and person.resumed_at is None  # the person's pause


async def test_a_persons_pause_holds_one_entry_and_leaves_the_agents_running() -> None:
    w = await _world()
    task = await w.task("t")
    token = str(uuid.uuid4())
    worker = await w.worker(token)
    mine = await _start(w, None, task)
    theirs = await _start(w, token, task, worker_id=worker)
    async with w.person() as s:
        paused = await tt.pause_timer(s, org_id=w.org, actor_id=w.user, task_id=task)
        assert paused.id == mine.id and paused.ended_at is None and paused.resumed_at is None
        resumed = await tt.resume_timer(s, org_id=w.org, actor_id=w.user, task_id=task)
        assert resumed.id == mine.id and resumed.resumed_at is not None
        with pytest.raises(UnprocessableError) as refused:
            await tt.pause_timer(s, org_id=w.org, actor_id=w.user, worker_id=worker)
        assert refused.value.code is MessageCode.TIMER_WORKER_NOT_A_PERSONS
    agent = await w.entry(theirs.id)
    assert agent.ended_at is None and agent.version == theirs.version


async def test_an_agents_pause_keeps_the_elapsed_billing_true(monkeypatch) -> None:
    """docs/adr/0083 bills agents as the union of their intervals. Agent A
    works 30 min, pauses an hour while agent B works, then works 30 min
    more: two hours of elapsed agent time, no overlap. A paused entry held
    open would span B's hour and the union would bill 75 minutes."""
    clock = [dt.datetime(2026, 1, 12, 9, 0, tzinfo=dt.UTC)]
    monkeypatch.setattr(tt, "_now", lambda: clock[0])

    def advance(minutes: int) -> None:
        clock[0] += dt.timedelta(minutes=minutes)

    w = await _world()
    task = await w.task("t")
    ta, tb = str(uuid.uuid4()), str(uuid.uuid4())
    wa, wb = await w.worker(ta), await w.worker(tb)
    await _start(w, ta, task, worker_id=wa)
    advance(30)
    async with w.agent(ta) as s:
        await tt.pause_timer(s, org_id=w.org, actor_id=w.user, worker_id=wa)
    await _start(w, tb, task, worker_id=wb)
    advance(60)
    async with w.agent(tb) as s:
        await tt.stop_timer(s, org_id=w.org, actor_id=w.user, worker_id=wb)
    async with w.agent(ta) as s:
        await tt.resume_timer(s, org_id=w.org, actor_id=w.user, worker_id=wa)
    advance(30)
    async with w.agent(ta) as s:
        await tt.stop_timer(s, org_id=w.org, actor_id=w.user, worker_id=wa)

    async with w.person() as s:
        entries = list(
            (await s.execute(sa.select(TimeEntry).where(TimeEntry.worker_id.in_([wa, wb]))))
            .scalars()
            .all()
        )
    # Observed failing (4500, the 75 minutes above) against a mutant that
    # held an agent's paused entry open the way a person's is.
    assert sum(tt._union_shares(entries).values()) == 2 * 3600
    assert len(entries) == 3  # one entry per active stretch


async def test_an_agent_adds_the_persons_time_and_is_recorded_as_its_writer() -> None:
    """docs/adr/0089: a model may add a finished entry to the person's time
    (the surfaces gate it behind ``time:log``). It is the person's entry, no
    worker, and it carries who wrote it. A bare token is bound to no
    assistant, so the kind is recorded and the identity is not."""
    w = await _world()
    task = await w.task("t")
    token = str(uuid.uuid4())
    async with w.agent(token) as s:
        entry = await tt.add_manual_entry(
            s,
            org_id=w.org,
            actor_id=w.user,
            task_id=task,
            started_at=_ago(hours=3),
            duration_seconds=979,
        )
    stored = await w.entry(entry.id)
    assert stored.user_id == w.user and stored.worker_id is None
    assert stored.duration_seconds == 979
    assert stored.entered_by_kind == "mcp_token"
    assert stored.entered_by is None
    async with w.person() as s:
        own = await tt.add_manual_entry(
            s,
            org_id=w.org,
            actor_id=w.user,
            task_id=task,
            started_at=_ago(hours=6),
            duration_seconds=60,
        )
    assert own.entered_by_kind is None and own.entered_by is None


async def test_the_server_writes_no_past_time() -> None:
    w = await _world()
    task = await w.task("t")
    async with tenant_session(str(w.org), str(w.user), actor_kind="system") as s:
        with pytest.raises(ForbiddenError) as refused:
            await tt.add_manual_entry(
                s,
                org_id=w.org,
                actor_id=w.user,
                task_id=task,
                started_at=_ago(hours=3),
                duration_seconds=60,
            )
    assert refused.value.code is MessageCode.AGENT_PERSON_ONLY


async def test_a_worker_is_serial_and_agents_run_beside_each_other() -> None:
    w = await _world()
    a, b = await w.task("a"), await w.task("b")
    t1, t2 = str(uuid.uuid4()), str(uuid.uuid4())
    w1, w2 = await w.worker(t1), await w.worker(t2)
    first = await _start(w, t1, a, worker_id=w1)
    other = await _start(w, t2, a, worker_id=w2)  # the same task, another agent
    second = await _start(w, t1, b, worker_id=w1)

    assert (await w.entry(first.id)).ended_at is not None
    assert (await w.entry(other.id)).ended_at is None
    assert (await w.entry(second.id)).ended_at is None
    async with w.agent(t1) as s:
        stopped = await tt.stop_timer(s, org_id=w.org, actor_id=w.user, worker_id=w1)
    assert stopped.id == second.id
    assert (await w.entry(other.id)).ended_at is None


# ---------------------------------------------------------------------------
# Section 3: it ends with the agent's last sign of life
# ---------------------------------------------------------------------------


async def test_closing_the_worker_ends_its_timer_now() -> None:
    w = await _world()
    task = await w.task("t")
    token = str(uuid.uuid4())
    worker = await w.worker(token)
    theirs = await _start(w, token, task, worker_id=worker)
    async with w.agent(token) as s:
        closed, _ = await workers_svc.close_worker(
            s, org_id=w.org, actor_id=w.user, worker_id=worker
        )

    ended = await w.entry(theirs.id)
    assert ended.ended_at == closed.closed_at
    assert ended.duration_seconds == int((ended.ended_at - ended.started_at).total_seconds())


async def test_a_silent_worker_closed_by_the_sweep_stops_counting_where_it_was_last_seen() -> None:
    w = await _world()
    task = await w.task("t")
    token = str(uuid.uuid4())
    worker = await w.worker(token)
    theirs = await _start(w, token, task, worker_id=worker)
    now = dt.datetime.now(dt.UTC)
    started, last_seen = now - dt.timedelta(hours=9), now - dt.timedelta(hours=7)
    await w.sql(
        "UPDATE time_entries SET started_at = :t, resumed_at = :t WHERE id = :e",
        t=started,
        e=theirs.id,
    )
    await w.sql("UPDATE agent_workers SET last_seen_at = :t WHERE id = :w", t=last_seen, w=worker)

    async with w.person() as s:
        closed = await workers_svc.close_idle(s, idle_for=dt.timedelta(hours=6))
    assert worker in closed

    ended = await w.entry(theirs.id)
    assert ended.ended_at == last_seen  # not the sweep's now
    assert ended.duration_seconds == 2 * 3600


@pytest.mark.parametrize("last", ["tool_call", "turn"])
async def test_a_dead_session_ends_its_agents_timer_at_its_last_sign_of_life(last: str) -> None:
    w = await _world()
    task = await w.task("t")
    hooks, token = str(uuid.uuid4()), str(uuid.uuid4())
    async with w.agent(hooks) as s:
        row, key = await sessions_svc.open_session(
            s,
            org_id=w.org,
            actor_id=w.user,
            agent=SessionAgent.CLAUDE_CODE,
            host_ref="cc-1",
            project="p",
            machine="lab",
        )
    worker = await w.worker(token, key)
    theirs = await _start(w, token, task, worker_id=worker)
    # The last sign of life is the later of the last call under the worker
    # and the session's last turn; then the process died, and nothing was
    # heard since.
    await w.sql(
        "UPDATE time_entries SET started_at = :t, resumed_at = :t WHERE id = :e",
        t=_ago(hours=1),
        e=theirs.id,
    )
    early, late = _ago(minutes=50), _ago(minutes=40)
    turn, last_call = (early, late) if last == "tool_call" else (late, early)
    await w.sql("UPDATE agent_sessions SET last_seen_at = :t WHERE id = :s", t=turn, s=row.id)
    await w.sql("UPDATE agent_workers SET last_seen_at = :t WHERE id = :w", t=last_call, w=worker)

    async with w.agent(hooks) as s:
        r = await sessions_svc.reconcile(
            s,
            org_id=w.org,
            actor_id=w.user,
            agent=SessionAgent.CLAUDE_CODE,
            machine="lab",
            alive=[],
        )
    assert r.closed == [row.id]

    ended = await w.entry(theirs.id)
    assert ended.ended_at == late  # not the reconcile's now
    # The worker stays open (a session row never closes it); its timer did not.
    async with w.person() as s:
        assert (await workers_svc.get_worker(s, org_id=w.org, worker_id=worker)).closed_at is None


async def test_a_session_its_host_ended_ends_its_agents_timer_then() -> None:
    w = await _world()
    task = await w.task("t")
    hooks, token = str(uuid.uuid4()), str(uuid.uuid4())
    async with w.agent(hooks) as s:
        row, key = await sessions_svc.open_session(
            s,
            org_id=w.org,
            actor_id=w.user,
            agent=SessionAgent.CLAUDE_CODE,
            host_ref="cc-2",
            project="p",
            machine="lab",
        )
    worker = await w.worker(token, key)
    theirs = await _start(w, token, task, worker_id=worker)
    async with w.agent(hooks) as s:
        closed = await sessions_svc.close_session(
            s, org_id=w.org, actor_id=w.user, session_id=row.id
        )

    assert (await w.entry(theirs.id)).ended_at == closed.closed_at


async def test_an_agent_never_seen_after_its_start_counted_nothing() -> None:
    w = await _world()
    task = await w.task("t")
    token = str(uuid.uuid4())
    worker = await w.worker(token)
    theirs = await _start(w, token, task, worker_id=worker)
    await w.sql(
        "UPDATE agent_workers SET last_seen_at = :t WHERE id = :w", t=_ago(hours=8), w=worker
    )
    async with w.person() as s:
        await workers_svc.close_idle(s, idle_for=dt.timedelta(hours=6))

    ended = await w.entry(theirs.id)
    assert ended.ended_at == ended.started_at
    assert ended.duration_seconds == 0


# ---------------------------------------------------------------------------
# Section 4: the rollback
# ---------------------------------------------------------------------------


def _alembic(step: str, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    getattr(command, step)(
        Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), revision
    )


@pytest.mark.usefixtures("own_migrated_database")
async def test_the_rollback_keeps_what_the_agents_timed() -> None:
    """The schema before ADR-0083 holds neither an agent's timer running beside
    the person's on one task nor an entry that ended where it started, and
    the rows this phase writes have both: the downgrade must not fail on them."""
    sync_url = os.environ.get("MYCELIUM_DATABASE_URL_SYNC")
    if not sync_url:
        pytest.skip("MYCELIUM_DATABASE_URL_SYNC not set")
    w = await _world()
    task = await w.task("shared")
    token = str(uuid.uuid4())
    mine = await _start(w, None, task)
    beside = await _start(w, token, task, worker_id=await w.worker(token))
    other = str(uuid.uuid4())
    still = await _start(w, other, task, worker_id=await w.worker(other))
    await w.sql(
        "UPDATE time_entries SET ended_at = started_at, resumed_at = NULL,"
        " duration_seconds = 0 WHERE id = :e",
        e=still.id,
    )

    engine = sa.create_engine(sync_url, future=True)
    try:
        await asyncio.to_thread(_alembic, "downgrade", "0042")
        with engine.connect() as conn:
            rows = dict(
                conn.execute(
                    sa.text(
                        "SELECT id, ended_at IS NULL FROM time_entries WHERE id IN (:a, :b, :c)"
                    ),
                    {"a": mine.id, "b": beside.id, "c": still.id},
                ).all()
            )
    finally:
        await asyncio.to_thread(_alembic, "upgrade", "head")
        engine.dispose()
    assert rows == {mine.id: True, beside.id: False, still.id: False}
