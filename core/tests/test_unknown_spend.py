"""A cost nobody declared is unknown, not zero (task dbd0d3df, docs/adr/0104).

The spend used to be ``coalesce(sum(cost), 0)``: a task whose agents declared
nothing had spent 0 tokens, so a limit in tokens or credits was always kept
and never stopped anything. Of 30 agent checks read on 15-16 December 2026,
11 had declared no tokens.

Observed failing on 062028bc on 2026-12-23: every test here but
``test_nothing_is_recorded_where_no_limit_needs_the_cost``, which holds there
because nothing was recorded at all. The first one read ``0`` for ``None``.
"""

from __future__ import annotations

import os
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.pool import NullPool
from test_verification_record import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _embedder,
    _Org,
    _org,
)

from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.escalation import EscalationReason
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
    o = await _org()
    task_id = await _started(o, tokens=1000)
    await o.take(task_id, await o.worker("holder"))
    st = await _state(o, task_id)
    assert (st.spend.tokens, st.checks.tokens) == (None, UNKNOWN)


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


async def test_the_weekly_measure_counts_a_task_once(_embedder: None) -> None:
    query = (Path(__file__).parents[2] / "scripts/perf/unknown_budgets.sql").read_text()
    # The owner role, as the query asks: the application's sees one workspace.
    engine = create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], poolclass=NullPool)

    def this_week() -> tuple[int, int]:
        with engine.connect() as conn:
            row = conn.execute(text(query)).mappings().all()[0]
            return row["tasks_unknown"], row["limited"]

    o = await _org()
    first = await _started(o, tokens=1000)
    await _held(o, first, None)
    before = this_week()
    second = await _started(o, credits=Decimal(1))
    await _held(o, second, None)
    await _held(o, second, None)
    after = this_week()
    assert after == (before[0] + 1, before[1] + 1)
