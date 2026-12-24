"""A cost nobody declared is unknown, not zero (task dbd0d3df, docs/adr/0104).

The spend used to be ``coalesce(sum(cost), 0)``: a task whose agents declared
nothing had spent 0 tokens, so a limit in tokens or credits was always kept
and never stopped anything. Of 30 agent checks read on 15-16 December 2026,
11 had declared no tokens.

Observed failing on 062028bc on 2026-12-23: every test here but
``test_nothing_is_recorded_where_no_limit_needs_the_cost``, which holds there
because nothing was recorded at all. The first one read ``0`` for ``None``.
Those below "what the first version missed" were observed failing on bb42905a,
the first version of the change, which an independent review measured, but for
the trigger's, whose subject is the migration and not the code.

Those below "what the independent check found" were run on be5fda39, which has
the second version, on 2026-12-24. Observed failing there: the two closes past
the budget, a person's possession, and the limit of no credits, which read the
text ``None``; and, above, the three of the upgrade, on the first form of
migration 0134. The others held already, and each guards something an edit
could lose unseen: planted faults in the count of the credits, in whose ended
possessions count, in the trigger of 0134 and in what it writes were each seen
by one of these tests.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import os
import uuid
from collections.abc import Awaitable, Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool
from test_task_close_check import as_owner  # type: ignore[import-not-found]
from test_verification_record import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    REPORT,
    _embedder,
    _Org,
    _org,
)

from mycelium_core.errors import ConflictError
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.escalation import EscalationReason
from mycelium_core.models.task_lease import LeaseRelease
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import escalations as esc_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services.verifications import PossessionCost

__all__ = ["_embedder"]

UNKNOWN = "unknown"


def _sql(statement: str, **params: Any) -> None:
    """As the tables' owner with the triggers on, which ``as_owner`` turns off."""
    engine = create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], poolclass=NullPool)
    with engine.begin() as conn:
        conn.execute(text(statement), params)


async def _limit(o: _Org, task_id: uuid.UUID, **limits: Any) -> None:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await esc_svc.set_budget(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            **{"tokens": None, "credits": None, "seconds": None, **limits},
        )


async def _state(o: _Org, task_id: uuid.UUID) -> esc_svc.State:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return await esc_svc.state_of(s, org_id=o.org, actor_id=o.user, task_id=task_id)


async def _started(o: _Org, **limits: Any) -> uuid.UUID:
    task_id = await o.task()
    if limits:
        await _limit(o, task_id, **limits)
    await o.move(PERSON, task_id, "working")
    return task_id


async def _held(o: _Org, task_id: uuid.UUID, cost: PossessionCost | None) -> None:
    """One agent holds the task and hands it into the station; the person
    puts it back to work, for the next one."""
    worker = await o.worker(uuid.uuid4().hex[:6])
    await o.take(task_id, worker)
    await o.move(AGENT, task_id, "checking", worker, **({"cost": cost} if cost else {}))
    await o.move(PERSON, task_id, "working")


async def _recorded(o: _Org, task_id: uuid.UUID) -> list[dict[str, Any]]:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return list(
            (
                await s.execute(
                    select(ActivityLog.diff)
                    .where(ActivityLog.entity_id == task_id, ActivityLog.action == "budget_unknown")
                    .order_by(ActivityLog.ts)
                )
            ).scalars()
        )


async def test_a_task_whose_agents_declared_nothing_has_an_unknown_spend(_embedder: None) -> None:
    o = await _org()
    task_id = await _started(o, tokens=10**6, credits=Decimal(5))
    await _held(o, task_id, None)
    st = await _state(o, task_id)
    assert (st.spend.tokens, st.spend.credits) == (None, None)
    assert (st.spend.possessions, st.spend.tokens_undeclared) == (1, 1)
    assert (st.checks.tokens, st.checks.credits) == (UNKNOWN, UNKNOWN)
    # Unknown is not spent: the task is not sent back to the person for it.
    assert st.escalations == []


async def test_some_declared_and_some_not_is_a_partial_spend(_embedder: None) -> None:
    o = await _org()
    task_id = await _started(o, tokens=1000)
    await _held(o, task_id, PossessionCost(tokens=600))
    assert (await _state(o, task_id)).checks.tokens == "within"
    await _held(o, task_id, None)
    st = await _state(o, task_id)
    assert (st.spend.tokens, st.spend.tokens_undeclared, st.spend.possessions) == (600, 1, 2)
    assert st.checks.tokens == UNKNOWN


async def test_a_partial_spend_that_reaches_the_limit_is_over_it(_embedder: None) -> None:
    o = await _org()
    task_id = await _started(o, tokens=1000)
    await _held(o, task_id, None)
    await _held(o, task_id, PossessionCost(tokens=1000))
    st = await _state(o, task_id)
    assert st.checks.tokens == "exceeded"
    assert [e.reason for e in st.escalations] == [EscalationReason.budget]


async def test_a_declared_zero_is_a_zero(_embedder: None) -> None:
    o = await _org()
    task_id = await _started(o, tokens=1000, credits=Decimal(1))
    await _held(o, task_id, PossessionCost(tokens=0, credits=Decimal(0)))
    st = await _state(o, task_id)
    assert (st.spend.tokens, st.spend.credits) == (0, 0)
    assert (st.checks.tokens, st.checks.credits) == ("within", "within")
    assert await _recorded(o, task_id) == []


async def test_what_only_a_person_held_spent_nothing(_embedder: None) -> None:
    """A person has no tokens to declare, and a task nobody held spent none."""
    o = await _org()
    task_id = await _started(o, tokens=1000)
    assert (await _state(o, task_id)).checks.tokens == "within"
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    st = await _state(o, task_id)
    assert (st.spend.tokens, st.spend.possessions, st.checks.tokens) == (0, 0, "within")


async def test_a_possession_still_held_has_not_declared_yet(_embedder: None) -> None:
    """Unknown for now, and told apart from an agent that left without
    declaring: the first ends with a declaration, the second never does."""
    o = await _org()
    task_id = await _started(o, tokens=1000)
    worker = await o.worker("holder")
    await o.take(task_id, worker)
    st = await _state(o, task_id)
    assert (st.spend.tokens, st.checks.tokens) == (None, UNKNOWN)
    assert (st.spend.held, st.spend.possessions, st.spend.tokens_undeclared) == (True, 0, 0)
    await o.move(AGENT, task_id, "checking", worker, cost=PossessionCost(tokens=5))
    st = await _state(o, task_id)
    assert (st.spend.tokens, st.spend.held, st.checks.tokens) == (5, False, "within")
    assert await _recorded(o, task_id) == []


async def test_seconds_are_measured_and_still_stop_the_task(_embedder: None) -> None:
    """The limit in seconds needs nobody to declare anything."""
    o = await _org()
    task_id = await _started(o, tokens=1000)
    await _held(o, task_id, None)
    assert (await _state(o, task_id)).checks.seconds is None
    await _limit(o, task_id, tokens=1000, seconds=0)
    st = await _state(o, task_id)
    assert (st.checks.tokens, st.checks.seconds) == (UNKNOWN, "exceeded")
    assert [e.reason for e in st.escalations] == [EscalationReason.budget]
    assert set(st.escalations[0].detail["over"]) == {"seconds"}


async def test_an_unknown_check_is_written_in_the_task_history(_embedder: None) -> None:
    """Once for each possession that ends so, with no amount in it: a limit
    is the owner's and the history is every member's. Taking the task again
    adds nothing."""
    o = await _org()
    task_id = await _started(o, tokens=1000)
    await _held(o, task_id, None)
    assert await _recorded(o, task_id) == [{"undeclared": {"tokens": 1}, "possessions": 1}]
    await _held(o, task_id, PossessionCost(tokens=1))
    assert [d["possessions"] for d in await _recorded(o, task_id)] == [1, 2]


@pytest.mark.parametrize("limits", [{}, {"seconds": 10**6}])
async def test_nothing_is_recorded_where_no_limit_needs_the_cost(
    _embedder: None, limits: dict[str, int]
) -> None:
    o = await _org()
    task_id = await _started(o, **limits)
    await _held(o, task_id, None)
    assert await _recorded(o, task_id) == []


# ----- what the first version missed ----------------------------------------


async def test_a_limit_of_zero_is_reached_by_an_unknown_spend(_embedder: None) -> None:
    """No spend is below zero, so nothing needs to be known."""
    o = await _org()
    task_id = await _started(o)
    await _held(o, task_id, None)
    await _limit(o, task_id, tokens=0)
    st = await _state(o, task_id)
    assert st.checks.tokens == "exceeded"
    assert [e.reason for e in st.escalations] == [EscalationReason.budget]


async def test_an_unknown_spend_stays_so_when_the_worker_s_row_goes(_embedder: None) -> None:
    """A deleted account takes its workers with it, and the lease keeps no
    holder: read off the holder, the spend became zero."""
    o = await _org()
    task_id = await _started(o, tokens=1000)
    worker = await o.worker("w")
    await o.take(task_id, worker)
    await o.move(AGENT, task_id, "checking", worker)
    as_owner(
        text("UPDATE task_leases SET holder_worker_id = NULL WHERE task_id = :t"), {"t": task_id}
    )
    st = await _state(o, task_id)
    assert (st.spend.tokens, st.spend.tokens_undeclared, st.checks.tokens) == (None, 1, UNKNOWN)


async def test_a_person_holding_under_a_worker_leaves_nothing_unknown(_embedder: None) -> None:
    o = await _org()
    task_id = await _started(o, tokens=1000)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        worker = await workers_svc.open_worker(s, org_id=o.org, actor_id=o.user, label="mine")
        await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=worker.id
        )
    st = await _state(o, task_id)
    assert (st.spend.tokens, st.spend.held, st.checks.tokens) == (0, False, "within")


async def _closed(o: _Org, task_id: uuid.UUID, worker: uuid.UUID) -> None:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await workers_svc.close_for_person(s, org_id=o.org, person_id=o.user, worker_ids=[worker])


async def _preempted(o: _Org, task_id: uuid.UUID, worker: uuid.UUID) -> None:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.preempt(s, org_id=o.org, actor_id=o.user, task_id=task_id)


async def _released(o: _Org, task_id: uuid.UUID, worker: uuid.UUID) -> None:
    async with o.session(AGENT, worker) as s:  # type: ignore[attr-defined]
        await leases_svc.release(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=LeaseRelease.explicit,
            worker_id=worker,
            handoff_owed=False,
        )


async def _reclaimed(o: _Org, task_id: uuid.UUID, worker: uuid.UUID) -> None:
    as_owner(
        text("UPDATE task_leases SET expires_at = now() - interval '1 second' WHERE task_id = :t"),
        {"t": task_id},
    )
    await o.take(task_id, await o.worker("next"))


async def _swept(o: _Org, task_id: uuid.UUID, worker: uuid.UUID) -> None:
    async with o.session({"actor_kind": "system"}) as s:  # type: ignore[attr-defined]
        await leases_svc.sweep_expired(s, now=dt.datetime.now(dt.UTC) + dt.timedelta(days=30))


async def _renewal_refused(o: _Org, task_id: uuid.UUID, worker: uuid.UUID) -> None:
    await _limit(o, task_id, tokens=1000, seconds=600)
    as_owner(
        text(
            "UPDATE task_leases SET acquired_at = now() - interval '590 seconds' WHERE task_id = :t"
        ),
        {"t": task_id},
    )
    with pytest.raises(ConflictError):
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await leases_svc.renew(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=worker, ttl_seconds=300
            )


async def _finished(o: _Org, task_id: uuid.UUID, worker: uuid.UUID) -> None:
    await o.move(AGENT, task_id, "checking", worker)


@pytest.mark.parametrize(
    "ends",
    [_finished, _released, _closed, _preempted, _reclaimed, _swept, _renewal_refused],
    ids=lambda f: f.__name__.strip("_"),
)
async def test_every_end_of_a_possession_is_recorded_once(
    _embedder: None, ends: Callable[[_Org, uuid.UUID, uuid.UUID], Awaitable[None]]
) -> None:
    o = await _org()
    task_id = await _started(o, tokens=1000)
    worker = await o.worker("w")
    await o.take(task_id, worker)
    await ends(o, task_id, worker)
    assert await _recorded(o, task_id) == [{"undeclared": {"tokens": 1}, "possessions": 1}]
    # Setting the budget ends nothing, so it records nothing.
    await _limit(o, task_id, tokens=2000)
    assert len(await _recorded(o, task_id)) == 1


async def test_the_database_says_who_took_it_and_keeps_it(_embedder: None) -> None:
    o = await _org()
    task_id = await _started(o)
    await o.take(task_id, await o.worker("w"))
    with pytest.raises(DBAPIError, match="a lease keeps"):
        _sql("UPDATE task_leases SET by_model = false WHERE task_id = :t", t=task_id)


async def _took(o: _Org, who: dict[str, str], *, worker: bool) -> uuid.UUID:
    task_id = await _started(o, tokens=1000)
    async with o.session(who) as s:  # type: ignore[attr-defined]
        held_by = (
            (await workers_svc.open_worker(s, org_id=o.org, actor_id=o.user, label="w")).id
            if worker
            else None
        )
        await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=held_by
        )
    return task_id


async def test_the_upgrade_reads_who_took_each_lease_from_the_moves(
    own_migrated_database: str, _embedder: None
) -> None:
    """Migration 0134 over leases already there: whose each was is what the
    database recorded as it was taken, not a guess from the token or the
    worker the lease names. A lease with no record is a model's: its spend is
    left unknown rather than made zero. Up, down and up again say the same,
    and no other column of a lease changes."""
    o = await _org()
    mediated = await _took(o, AGENT, worker=True)
    by_model = {"an agent": await _took(o, AGENT, worker=True), "a Telegram turn": mediated}
    by_person = {
        "a person": await _took(o, PERSON, worker=False),
        "a person under a worker": await _took(o, PERSON, worker=True),
        "a person who gave it back": (given_back := await _took(o, PERSON, worker=False)),
    }
    unrecorded = await _took(o, PERSON, worker=False)
    engine = create_engine(own_migrated_database, poolclass=NullPool)

    def leases() -> dict[uuid.UUID, dict[str, Any]]:
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT to_jsonb(l) AS row, l.task_id FROM task_leases l"))
            return {r.task_id: r.row for r in rows}

    as_owner(text("DELETE FROM task_moves WHERE kind = 'take' AND task_id = :t"), {"t": unrecorded})
    as_owner(
        text("UPDATE task_moves SET mover_class = 'mediated' WHERE kind = 'take' AND task_id = :t"),
        {"t": mediated},
    )
    # The live leases are written before the ended ones, by a statement apart.
    as_owner(
        text(
            "UPDATE task_leases SET released_at = now(), release_reason = 'handoff'"
            " WHERE task_id = :t"
        ),
        {"t": given_back},
    )
    before = leases()
    assert len(before) == 6
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    for _ in range(2):
        command.downgrade(config, "0133")
        assert "by_model" not in leases()[unrecorded]
        command.upgrade(config, "0134")
        after = leases()
        for who, task_id in by_model.items():
            assert after[task_id]["by_model"] is True, who
        for who, task_id in by_person.items():
            assert after[task_id]["by_model"] is False, who
        assert after[unrecorded]["by_model"] is True
        for task_id, row in after.items():
            assert row | {"by_model": None} == before[task_id] | {"by_model": None}


@contextlib.contextmanager
def _before_the_rows_are_written(act: Callable[[], None]) -> Iterator[None]:
    """Run ``act`` as the upgrade is about to write the leases already there:
    what it still locks then, it locks for as long as that takes."""

    def seen(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        if statement.lstrip().startswith("UPDATE task_leases"):
            act()

    event.listen(Engine, "before_cursor_execute", seen)
    try:
        yield
    finally:
        event.remove(Engine, "before_cursor_execute", seen)


async def test_the_upgrade_fills_the_column_while_the_leases_are_read(
    own_migrated_database: str, _embedder: None
) -> None:
    """The exclusive lock the column needs is gone by then: a reader that will
    not wait reads the table. Under it, 300,015 leases kept every reader out
    for 56.9 s."""
    o = await _org()
    await _took(o, PERSON, worker=False)
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    command.downgrade(config, "0133")
    reader = create_engine(own_migrated_database, poolclass=NullPool)
    read: list[int] = []

    def look() -> None:
        with reader.connect() as conn:
            conn.execute(text("SET lock_timeout = '1s'"))
            read.append(conn.execute(text("SELECT count(*) FROM task_leases")).scalar_one())

    with _before_the_rows_are_written(look):
        command.upgrade(config, "0134")
    assert set(read) == {1}


async def test_an_upgrade_stopped_as_it_fills_the_column_is_finished_by_the_next(
    own_migrated_database: str, _embedder: None
) -> None:
    """The column is committed before the rows are written, so a failure there
    leaves a schema at 0133 with the column in it."""
    o = await _org()
    agents, persons = await _took(o, AGENT, worker=True), await _took(o, PERSON, worker=True)
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    command.downgrade(config, "0133")
    engine = create_engine(own_migrated_database, poolclass=NullPool)

    def stop() -> None:
        raise RuntimeError("stopped")

    with _before_the_rows_are_written(stop), pytest.raises(RuntimeError, match="stopped"):
        command.upgrade(config, "0134")
    with engine.connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0133"
    command.upgrade(config, "0134")
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT task_id, by_model FROM task_leases")).tuples().all()
    assert dict(rows) == {agents: True, persons: False}


async def test_the_weekly_measure_counts_a_task_once(_embedder: None) -> None:
    query = (Path(__file__).parents[2] / "scripts/perf/unknown_budgets.sql").read_text()
    # The owner role, as the query asks: the application's sees one workspace.
    engine = create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], poolclass=NullPool)

    def this_week() -> int:
        with engine.connect() as conn:
            return int(conn.execute(text(query)).mappings().all()[0]["tasks_unknown"])

    o = await _org()
    first = await _started(o, tokens=1000)
    await _held(o, first, None)
    before = this_week()
    second = await _started(o, credits=Decimal(1))
    await _held(o, second, None)
    await _held(o, second, None)
    after = this_week()
    assert after == before + 1


# ----- what the independent check found --------------------------------------


async def test_an_agent_that_closes_the_task_past_its_budget_asks_nothing(
    _embedder: None,
) -> None:
    """The check that closes the work spends the rest of the budget: there is
    nothing left to spend on, and a finished task waited for a person."""
    o = await _org()
    task_id = await _started(o, tokens=1000)
    author, checker = await o.worker("a"), await o.worker("b")
    await o.take(task_id, author)
    await o.move(AGENT, task_id, "checking", author, cost=PossessionCost(tokens=600))
    await o.take(task_id, checker)
    await o.move(AGENT, task_id, "closed", checker, report=REPORT, cost=PossessionCost(tokens=600))
    st = await _state(o, task_id)
    assert (st.spend.tokens, st.checks.tokens) == (1200, "exceeded")
    assert st.escalations == []


async def test_a_person_who_closes_a_task_waiting_for_its_budget_is_not_asked_again(
    _embedder: None,
) -> None:
    """The close is the decision, with a possession live or not."""
    o = await _org()
    task_id = await _started(o, tokens=1000)
    await _held(o, task_id, PossessionCost(tokens=1000))
    assert len((await _state(o, task_id)).escalations) == 1
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    await o.move(PERSON, task_id, "checking")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    await o.move(PERSON, task_id, "closed")
    st = await _state(o, task_id)
    assert [e for e in st.escalations if e.resolved_at is None] == []
    assert len(st.escalations) == 1


async def test_a_person_s_possession_records_no_unknown_budget(_embedder: None) -> None:
    """The weekly measure counts the tasks an agent left unknown that week: a
    person's possession ending on one counted it again."""
    o = await _org()
    task_id = await _started(o, tokens=1000)
    await _held(o, task_id, None)
    assert len(await _recorded(o, task_id)) == 1
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    await o.move(PERSON, task_id, "checking")
    assert (await _state(o, task_id)).checks.tokens == UNKNOWN
    assert len(await _recorded(o, task_id)) == 1


async def test_what_a_person_took_and_gave_back_is_not_an_undeclared_cost(
    _embedder: None,
) -> None:
    o = await _org()
    task_id = await _started(o, tokens=1000)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=task_id)
        await leases_svc.release(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, reason=LeaseRelease.explicit
        )
    st = await _state(o, task_id)
    assert (st.spend.tokens, st.spend.possessions, st.checks.tokens) == (0, 0, "within")
    assert await _recorded(o, task_id) == []


async def test_a_limit_of_no_credits_reached_by_an_unknown_spend_names_no_amount(
    _embedder: None,
) -> None:
    """The amount spent was stored as the text "None"."""
    o = await _org()
    task_id = await _started(o)
    await _held(o, task_id, None)
    await _limit(o, task_id, tokens=0, credits=Decimal(0))
    st = await _state(o, task_id)
    assert st.checks.credits == "exceeded"
    assert st.escalations[0].detail["over"] == {
        "tokens": {"spent": None, "budget": 0},
        "credits": {"spent": None, "budget": "0"},
    }


async def test_tokens_and_credits_are_judged_each_by_its_own_count(_embedder: None) -> None:
    o = await _org()
    task_id = await _started(o, tokens=1000, credits=Decimal(5))
    await _held(o, task_id, PossessionCost(tokens=10))
    st = await _state(o, task_id)
    assert (st.checks.tokens, st.checks.credits) == ("within", UNKNOWN)
    assert (st.spend.tokens, st.spend.credits) == (10, None)
    assert await _recorded(o, task_id) == [{"undeclared": {"credits": 1}, "possessions": 1}]
    await _held(o, task_id, PossessionCost(credits=Decimal("4.9999")))
    st = await _state(o, task_id)
    assert (st.checks.tokens, st.checks.credits) == (UNKNOWN, UNKNOWN)
    assert (await _recorded(o, task_id))[1]["undeclared"] == {"tokens": 1, "credits": 1}
    await _held(o, task_id, PossessionCost(credits=Decimal("0.0001")))
    st = await _state(o, task_id)
    assert st.checks.credits == "exceeded"
    assert [set(e.detail["over"]) for e in st.escalations] == [{"credits"}]


async def test_one_token_below_the_limit_is_within_it_until_a_cost_is_missing(
    _embedder: None,
) -> None:
    o = await _org()
    task_id = await _started(o, tokens=1000)
    await _held(o, task_id, PossessionCost(tokens=999))
    st = await _state(o, task_id)
    assert (st.checks.tokens, st.escalations) == ("within", [])
    await _held(o, task_id, None)
    st = await _state(o, task_id)
    assert (st.checks.tokens, st.escalations) == (UNKNOWN, [])


async def test_a_checker_s_possession_counts_and_a_reopened_round_goes_on_from_it(
    _embedder: None,
) -> None:
    o = await _org()
    task_id = await _started(o, tokens=1000)
    author, checker = await o.worker("a"), await o.worker("b")
    await o.take(task_id, author)
    await o.move(AGENT, task_id, "checking", author, cost=PossessionCost(tokens=100))
    await o.take(task_id, checker)
    await o.move(AGENT, task_id, "closed", checker, report=REPORT)
    st = await _state(o, task_id)
    assert (st.spend.tokens, st.spend.possessions, st.spend.tokens_undeclared) == (100, 2, 1)
    # The close escalates nothing and still records that the limit is unknown.
    assert await _recorded(o, task_id) == [{"undeclared": {"tokens": 1}, "possessions": 2}]
    await o.move(PERSON, task_id, "working")
    await _held(o, task_id, PossessionCost(tokens=1))
    st = await _state(o, task_id)
    assert (st.spend.tokens, st.spend.possessions, st.checks.tokens) == (101, 3, UNKNOWN)


async def test_ends_at_once_of_one_possession_record_it_once(_embedder: None) -> None:
    """Two releases and two sweeps of one possession, four times over."""
    o = await _org()
    for _ in range(4):
        task_id = await _started(o, tokens=1000)
        worker = await o.worker(uuid.uuid4().hex[:6])
        await o.take(task_id, worker)
        await asyncio.gather(
            _released(o, task_id, worker),
            _swept(o, task_id, worker),
            _released(o, task_id, worker),
            _swept(o, task_id, worker),
            return_exceptions=True,
        )
        assert len(await _recorded(o, task_id)) == 1


async def test_a_worker_deleted_while_it_holds_leaves_the_spend_unknown(_embedder: None) -> None:
    o = await _org()
    task_id = await _started(o, tokens=1000)
    worker = await o.worker("w")
    await o.take(task_id, worker)
    _sql("DELETE FROM agent_workers WHERE id = :w", w=worker)
    st = await _state(o, task_id)
    assert (st.spend.held, st.checks.tokens) == (True, UNKNOWN)
    await _swept(o, task_id, worker)
    st = await _state(o, task_id)
    assert (st.spend.held, st.spend.tokens, st.spend.tokens_undeclared) == (False, None, 1)
    assert await _recorded(o, task_id) == [{"undeclared": {"tokens": 1}, "possessions": 1}]


async def test_the_guard_of_0134_refuses_all_that_the_one_of_0063_did(_embedder: None) -> None:
    o = await _org()
    task_id = await _started(o, tokens=1000)
    worker = await o.worker("w")
    await o.take(task_id, worker)
    cost = PossessionCost(tokens=5, credits=Decimal(1))
    await o.move(AGENT, task_id, "checking", worker, cost=cost)
    for change in (
        "acquired_at = now() - interval '1 day'",
        "work_round = work_round + 1",
        "in_station = NOT in_station",
        "by_model = NOT by_model",
        "cost_tokens = 4",
        "cost_tokens = NULL",
        "cost_tokens = -1",
        "cost_credits = 0.5",
        "cost_credits = NULL",
        "released_at = now() + interval '1 day'",
        "release_reason = 'expired'",
        "expires_at = now() + interval '9 day'",
        "renewed_at = now()",
        "holder_worker_id = gen_random_uuid()",
        "holder_user_id = gen_random_uuid()",
        "holder_identity_id = gen_random_uuid()",
        "state_id = gen_random_uuid()",
    ):
        with pytest.raises(DBAPIError, match=r"a lease|a released"):
            _sql(
                f"UPDATE task_leases SET {change} WHERE task_id = :t",  # noqa: S608 - literals above
                t=task_id,
            )


async def test_a_lease_born_with_a_flag_of_its_own_is_given_the_callers(_embedder: None) -> None:
    """The owner's session has no caller, so what it takes is no model's."""
    o = await _org()
    task_id = await _started(o, tokens=1000)
    _sql(
        "INSERT INTO task_leases (id, org_id, task_id, state_id, expires_at, by_model, cost_tokens)"
        " SELECT gen_random_uuid(), org_id, id, state_id, now() + interval '1 hour', true, 9"
        " FROM tasks WHERE id = :t",
        t=task_id,
    )
    st = await _state(o, task_id)
    assert (st.spend.tokens, st.spend.held) == (0, False)


async def test_the_application_role_may_not_write_who_took_a_lease(_embedder: None) -> None:
    o = await _org()
    task_id = await _started(o, tokens=1000)
    await _held(o, task_id, None)
    with pytest.raises(DBAPIError, match="permission denied"):
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await s.execute(
                text("UPDATE task_leases SET by_model = false WHERE task_id = :t"), {"t": task_id}
            )
