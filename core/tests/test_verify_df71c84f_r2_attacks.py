"""The budget bound of theory/Lease.sym read on the rows, to the microsecond.

``TAKE_WITHIN_BUDGET`` and ``RENEW_WITHIN_BUDGET`` state, without slack,
that a model's deadline counted from its row's start plus what the task's
other possessions spent is at most the budget. The model's times are whole
seconds; the rows' are microseconds, and the code truncates the spend to
whole seconds (``int()`` in ``escalations.spent`` and
``escalations.renewal_over_budget``). With an earlier possession of 50.5
seconds the take is granted 70 of a 120 budget, and the rows hold 120.5; a
renewal checked as 300 + 160 against 460 holds 461 and more.

These tests state the theorem's inequality exactly as Lease.sym does. They
were strict xfail while the code truncated; the third round of the task
rounds the spend up, once per count. The renewal whose rows hold 461 s of
460 is refused, as ``LRENEW`` requires (the test of the second check
assumed it extended, which only the truncation allowed), and the third
check added its sibling within the budget and the take over several
fractional rows, one still unreleased, which fixes the rounding to once per
count rather than once per row.

Written by the second and third independent checks of task df71c84f.
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy import select
from test_escalation import _budget_seconds  # type: ignore[import-not-found]
from test_task_close_check import as_owner  # type: ignore[import-not-found]
from test_verification_record import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _embedder,
    _Org,
    _org,
)
from tests_helpers import leave_handoff

from mycelium_core.errors import ConflictError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.task_lease import LeaseRelease, TaskLease
from mycelium_core.services import task_leases as leases_svc

__all__ = ["_embedder"]


async def _rows(o: _Org, task_id: uuid.UUID) -> list[TaskLease]:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return list(
            (
                await s.execute(
                    select(TaskLease).where(TaskLease.task_id == task_id).order_by(TaskLease.fence)
                )
            )
            .scalars()
            .all()
        )


async def _released_after(o: _Org, task_id: uuid.UUID, w: uuid.UUID, seconds: float) -> None:
    """An earlier possession that held the task exactly ``seconds``, a
    fraction of a second included: taken, given back, and its start planted
    that far before its end."""
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        lease = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w
        )
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await leave_handoff(s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w)
        await leases_svc.release(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=LeaseRelease.explicit,
            worker_id=w,
        )
    as_owner(
        TaskLease.__table__.update()
        .where(TaskLease.id == lease.id)
        .values(acquired_at=TaskLease.__table__.c.released_at - dt.timedelta(seconds=seconds))
    )


def _spent_by_others(rows: list[TaskLease], live: TaskLease) -> float:
    # The code's sum, coalesce(released_at, now) - acquired_at, over the
    # rows other than the live one, all released here.
    return sum(
        (r.released_at - r.acquired_at).total_seconds()  # type: ignore[operator]
        for r in rows
        if r.id != live.id
    )


async def test_a_take_when_the_spend_equals_the_budget_is_refused(_embedder: None) -> None:
    """``LTAKE`` of a model requires HELD_TO < bud + HELD_FROM: spent strictly
    below the budget. An earlier possession of exactly 120 s on a 120 s
    budget leaves nothing, and the take is refused (``after_spend`` with
    ``>=``, then ``assert_not_waiting``). With ``>`` in its place the take
    was admitted and granted a deadline of now, a step Lease.sym does not
    have; no test of the slice noticed (second check of task df71c84f)."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _budget_seconds(o, task_id, 120)
    w = await o.worker("holder")
    await _released_after(o, task_id, w, 120)
    with pytest.raises(ConflictError) as refused:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await leases_svc.acquire(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, ttl_seconds=60
            )
    assert refused.value.code == MessageCode.TASK_ESCALATED
    assert [r for r in await _rows(o, task_id) if r.released_at is None] == []


async def test_a_take_after_a_fractional_spend_stays_within_the_budget(_embedder: None) -> None:
    """``TAKE_WITHIN_BUDGET``: EXP + HELD_TO <= bud + HELD_FROM + AC, i.e.
    (expires_at - acquired_at) + spent <= budget. 120 s of budget, 50.5
    spent: the code grants 70 (int(50.5) = 50), and the rows hold 120.5."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _budget_seconds(o, task_id, 120)
    w = await o.worker("holder")
    await _released_after(o, task_id, w, 50.5)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        lease = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, ttl_seconds=86400
        )
    rows = await _rows(o, task_id)
    granted = (lease.expires_at - lease.acquired_at).total_seconds()
    assert granted + _spent_by_others(rows, lease) <= 120, (granted, _spent_by_others(rows, lease))


async def _plant_renewal(o: _Org, budget: int, before: float, live: float) -> uuid.UUID:
    """A task with ``budget`` seconds, an earlier possession of exactly
    ``before`` seconds, and the holder's live possession taken ``live``
    seconds before the planting's clock. Returns the task."""
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _budget_seconds(o, task_id, budget)
    w = await o.worker("holder")
    await _released_after(o, task_id, w, before)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        lease = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, ttl_seconds=60
        )
    as_owner(
        TaskLease.__table__.update()
        .where(TaskLease.id == lease.id)
        .values(acquired_at=sa.func.now() - dt.timedelta(seconds=live))
    )
    return task_id


async def _renew(o: _Org, task_id: uuid.UUID) -> TaskLease:
    rows = await _rows(o, task_id)
    w = next(r for r in rows if r.released_at is None).holder_worker_id
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        return await leases_svc.renew(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, ttl_seconds=60
        )


def _held(rows: list[TaskLease]) -> float:
    # Every row ended here: what the task's possessions held, exactly.
    return sum((r.released_at - r.acquired_at).total_seconds() for r in rows)  # type: ignore[operator]


async def test_a_renewal_past_the_budget_by_a_fraction_ends_the_possession(
    _embedder: None,
) -> None:
    """``RENEW_WITHIN_BUDGET``, its other branch: a renewal whose rows would
    hold more than the budget ends the possession (``LEND`` within
    ``LRENEW``). 460 s of budget, 300.5 spent by an earlier possession, the
    live one taken 100.5 s ago renewing a minute: 461 s and more, past 460.
    Truncated to whole seconds, as before the third round of the task, the
    code counted 300 + 160 = 460 and extended, and the rows held 461; this
    test was then strict xfail on the extension, and is rewritten by the
    third check of task df71c84f to expect the refusal ``LRENEW`` requires.
    Observed failing (no refusal) on 2026-12-12 with escalations.py of
    cbeac6bf."""
    o = await _org()
    task_id = await _plant_renewal(o, 460, 300.5, 100.5)
    with pytest.raises(ConflictError) as refused:
        await _renew(o, task_id)
    assert refused.value.code == MessageCode.LEASE_BUDGET_SPENT
    rows = await _rows(o, task_id)
    assert [r for r in rows if r.released_at is None] == []
    assert _held(rows) <= 460, _held(rows)


async def test_a_renewal_after_a_fractional_spend_within_the_budget_extends(
    _embedder: None,
) -> None:
    """``RENEW_WITHIN_BUDGET``, the branch that extends, and
    ``RENEW_WITHIN_ENABLED``: 460 s of budget, 300.2 spent before, the live
    possession taken 99.3 s ago renewing a minute, so the rows hold 459.5 s
    and the few milliseconds between the planting and the renewal. Within
    the budget: the renewal extends, and the deadline it records plus what
    the other rows spent is within the budget. Rounded per row (301 + 160 =
    461) the renewal was refused; observed failing so on 2026-12-12 (third
    check of task df71c84f). Truncation extends it too, so no form of the
    code before the third round can make this test red: it holds the
    rounding to once per count from the other side."""
    o = await _org()
    task_id = await _plant_renewal(o, 460, 300.2, 99.3)
    renewed = await _renew(o, task_id)
    assert renewed.released_at is None
    rows = await _rows(o, task_id)
    held = (renewed.expires_at - renewed.acquired_at).total_seconds()
    assert held + _spent_by_others(rows, renewed) <= 460, (held, _spent_by_others(rows, renewed))


async def test_a_take_over_fractional_rows_one_unreleased_counts_their_sum_rounded_once(
    _embedder: None,
) -> None:
    """``GRANT`` of ``LTAKE`` over several rows: two possessions of 10.1 s
    given back and a third taken 10 s before the planting, expired and never
    released, spend 30.2 s and the milliseconds to the take. Rounded up
    once, that is 31, and a model asking a day of a 120 s budget is granted
    89. Truncated (30, granted 90) the rows hold more than the budget; rounded
    per row (11 + 11 + 11 = 33, granted 87) the take is refused two seconds
    the budget leaves, against what ADR-0104 and theory/README.md state;
    rounded to nearest (30) as truncated. Observed failing on 2026-12-12 with
    each of the three (third check of task df71c84f). The equality holds
    while the planting-to-take delay is under 0.8 s."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _budget_seconds(o, task_id, 120)
    gone = await o.worker("gone")
    await _released_after(o, task_id, gone, 10.1)
    await _released_after(o, task_id, gone, 10.1)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        expired = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=gone, ttl_seconds=60
        )
    as_owner(
        TaskLease.__table__.update()
        .where(TaskLease.id == expired.id)
        .values(
            acquired_at=sa.func.now() - dt.timedelta(seconds=10),
            expires_at=sa.func.now() - dt.timedelta(seconds=1),
        )
    )
    w = await o.worker("holder")
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        lease = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, ttl_seconds=86400
        )
    rows = await _rows(o, task_id)
    before = _spent_by_others(rows, lease)
    granted = (lease.expires_at - lease.acquired_at).total_seconds()
    assert 30.2 < before < 31, before
    assert granted == 89, (granted, before)
    assert granted + before <= 120
