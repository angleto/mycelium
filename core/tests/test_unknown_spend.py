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
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import os
import uuid
from collections.abc import Awaitable, Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool
from test_task_close_check import as_owner  # type: ignore[import-not-found]
from test_verification_record import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _embedder,
    _Org,
    _org,
)

from mycelium_core.errors import ConflictError
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.escalation import EscalationReason
from mycelium_core.models.task_lease import LeaseRelease, TaskLease
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import escalations as esc_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services.verifications import PossessionCost

__all__ = ["_embedder"]

UNKNOWN = "unknown"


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
    engine = create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], poolclass=NullPool)
    with pytest.raises(DBAPIError, match="a lease keeps"), engine.begin() as conn:
        conn.execute(
            text("UPDATE task_leases SET by_model = false WHERE task_id = :t"), {"t": task_id}
        )


async def test_the_backfill_reads_what_the_rows_kept(_embedder: None) -> None:
    """A row with a token or a worker was a model's; one with neither, a person's."""
    path = next((Path(__file__).parents[1] / "migrations/versions").glob("0129_*.py"))
    spec = importlib.util.spec_from_file_location("migration_0129", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    o = await _org()
    modelled, personal = await _started(o), await _started(o)
    await o.take(modelled, await o.worker("w"))
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=personal)
    as_owner(text("UPDATE task_leases SET by_model = false WHERE org_id = :o"), {"o": o.org})
    as_owner(text(migration.BACKFILL))
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        rows = dict((await s.execute(select(TaskLease.task_id, TaskLease.by_model))).tuples().all())
    assert (rows[modelled], rows[personal]) == (True, False)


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
