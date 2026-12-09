"""The escalation slice over sequences of operations (theory/Escalate.sym).

``test_escalation.py`` checks each operation once. These tests check what
the theory proves about creation and about any sequence: a new task starts
counted at zero and not waiting (Escalate.sym, ``ESC_CREATE_OK``); a change of
project or of threshold that takes the task out of no station keeps its
count and its wait and takes the new threshold (``HOME_KEEPS``); after every
step of a mixed sequence, a task that does not wait has counted fewer
send-backs than the highest threshold a person set (Escalate.sym,
``ESC_RUN_KEEPS``); and what a model is granted, added to what the task already
spent, never passes its budget in seconds (``HRUN_KEEPS``, ``NO_OVERRUN``).
"""

from __future__ import annotations

import datetime as dt
import random
import uuid

import pytest
from sqlalchemy import select
from test_escalation import (  # type: ignore[import-not-found]
    SENT_BACK,
    _back,
    _budget_seconds,
    _open,
    _resolve,
    _state,
    _threshold,
)
from test_task_close_check import as_owner  # type: ignore[import-not-found]
from test_verification_record import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _embedder,
    _Org,
    _org,
)
from test_verify_round9_attacks import _project_on  # type: ignore[import-not-found]

from mycelium_core.errors import ConflictError, DomainError
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.models.task_lease import LeaseRelease, TaskLease
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import escalations as esc_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc

__all__ = ["_embedder"]


async def _to(o: _Org, task_id: uuid.UUID, name: str, who: dict[str, str] = PERSON) -> None:
    """Move the task to the state called ``name`` of its own workflow."""
    version = await o.version(task_id)
    async with o.session(who) as s:  # type: ignore[attr-defined]
        wid = (await wf_svc.effective_workflow_for_task(s, o.org, task_id)).id
        sid = (
            await s.execute(
                select(WorkflowState.id).where(
                    WorkflowState.workflow_id == wid, WorkflowState.name == name
                )
            )
        ).scalar_one()
        await tasks_svc.set_state(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            expected_version=version,
            state_id=sid,
        )


async def _state_name(o: _Org, task_id: uuid.UUID) -> str:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        t = await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
        return (await s.get(WorkflowState, t.state_id)).name  # type: ignore[union-attr]


async def _rehome(
    o: _Org, task_id: uuid.UUID, project: uuid.UUID, who: dict[str, str] = PERSON
) -> None:
    # An agent writes as a worker of its own.
    worker = await o.worker("mover") if who is AGENT else None
    async with o.session(who, worker) as s:  # type: ignore[attr-defined]
        await tasks_svc.attach_tag(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, tag_id=project
        )


async def _workflow_of(o: _Org, project: uuid.UUID) -> uuid.UUID:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        wid = (
            await s.execute(
                select(ProjectProfile.workflow_id).where(ProjectProfile.tag_id == project)
            )
        ).scalar_one()
    assert wid is not None
    return wid


async def test_a_new_task_starts_counted_at_zero_and_not_waiting(_embedder: None) -> None:
    """Escalate.sym, ``ESC_CREATE_OK``: a task is created with no send-back
    counted, no reason open, and its workflow's threshold, whatever the
    other tasks of the workspace went through.

    Observed failing on 2026-12-08 with ``failures_since_last`` counting the
    send-backs of every task, not only this one's."""
    o = await _org()
    await _threshold(o, 3)
    busy = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.move(PERSON, busy, "working")
    for _ in range(2):
        await o.take(busy, author)
        await o.move(AGENT, busy, "checking", author)
        await o.take(busy, checker)
        await o.move(AGENT, busy, "working", checker, report=SENT_BACK)
    assert (await _state(o, busy)).failures == 2

    fresh = await o.task()
    st = await _state(o, fresh)
    assert (st.failures, st.threshold, st.escalations) == (0, 3, [])


@pytest.mark.parametrize(
    "how", ["agent moves it", "person moves it", "project's workflow", "threshold"]
)
async def test_a_rehome_out_of_no_station_keeps_the_count_and_takes_the_new_threshold(
    _embedder: None, how: str
) -> None:
    """Escalate.sym, ``HOME_KEEPS``: a task that sits outside any checking
    station and comes under another threshold keeps its count and its wait
    as they were, and the threshold it is measured against becomes the new
    one. A count above the new threshold is allowed (the bound is the
    highest threshold, not the task's own), and waits for the next
    send-back to return the task. The four ways a task comes under another
    threshold, one per case: an agent or a person moves it to a project
    whose workflow has another, a person gives its project another
    workflow, a person changes its workflow's threshold.

    Observed failing on 2026-12-08 with ``realign_state`` counting every
    change of workflow into a state that is not a station as a send-back;
    on 2026-12-09 the same break fails all four cases (verification of task
    afe570cd), the fourth only in its setup, the first move into a project:
    a change of threshold moves no task, and no break of it was tried."""
    o = await _org()
    low = await _project_on(o, 2, stations=True)
    high = await _project_on(o, 4, stations=True)
    task_id = await o.task()
    await _rehome(o, task_id, high)
    await _to(o, task_id, "working")
    for _ in range(3):
        await _to(o, task_id, "checking")
        await _to(o, task_id, "working")
    before = await _state(o, task_id)
    assert (before.failures, before.threshold, await _open(o, task_id)) == (3, 4, None)

    if how == "agent moves it":
        await _rehome(o, task_id, low, AGENT)
    elif how == "person moves it":
        await _rehome(o, task_id, low)
    elif how == "project's workflow":
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            version = (
                await s.execute(select(ProjectProfile.version).where(ProjectProfile.tag_id == high))
            ).scalar_one()
            await wf_svc.set_project_workflow(
                s,
                org_id=o.org,
                actor_id=o.user,
                project_tag_id=high,
                workflow_id=await _workflow_of(o, low),
                expected_version=version,
            )
    else:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await esc_svc.set_threshold(
                s,
                org_id=o.org,
                actor_id=o.user,
                workflow_id=await _workflow_of(o, high),
                failures=2,
            )

    assert await _state_name(o, task_id) == "working"
    after = await _state(o, task_id)
    assert (after.failures, after.threshold, await _open(o, task_id)) == (3, 2, None)


async def _inv(o: _Org, task_id: uuid.UUID, n: int) -> None:
    """``ESC_INV n``: the threshold is one a person set, at most ``n``, and a
    task that does not wait has counted fewer than ``n`` send-backs."""
    st = await _state(o, task_id)
    waits = await _open(o, task_id) is not None
    assert st.threshold <= n, (st.threshold, n)
    assert waits or st.failures < n, (st.failures, n)


async def test_any_sequence_keeps_a_task_that_does_not_wait_below_the_highest_threshold(
    _embedder: None,
) -> None:
    """Escalate.sym, ``ESC_RUN_KEEPS``: from creation, after every step of a
    seeded sequence of agents' send-backs, a person's send-backs, changes of
    threshold and the person's resolutions, the task satisfies ``ESC_INV n`` with
    ``n`` the highest threshold set so far.

    Observed failing on 2026-12-08 with ``after_check`` never escalating on
    the count: the send-backs pass the highest threshold and nothing
    waits."""
    rng = random.Random(20261208)  # noqa: S311 -- a seeded sequence of operations, not a secret
    o = await _org()
    n = 3
    await _threshold(o, n)
    task_id = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.move(PERSON, task_id, "working")
    await _inv(o, task_id, n)
    for _ in range(14):
        waits = await _open(o, task_id) is not None
        op = rng.choice(["agent", "agent", "person", "threshold", "resolve"])
        if op == "agent" and not waits:
            await o.take(task_id, author)
            await o.move(AGENT, task_id, "checking", author)
            await o.take(task_id, checker)
            try:
                await o.move(AGENT, task_id, "working", checker, report=SENT_BACK)
            except DomainError as exc:
                # The send-back that returns the task asks for a proposal.
                assert exc.params == {"reason": "proposal_missing"}
                await o.move(AGENT, task_id, "working", checker, report=_back("split it"))
        elif op == "person":
            await o.move(PERSON, task_id, "checking")
            await o.move(PERSON, task_id, "working")
        elif op == "threshold":
            t = rng.randint(1, 5)
            n = max(n, t)
            await _threshold(o, t)
        elif op == "resolve" and waits:
            await _resolve(o, task_id)
        await _inv(o, task_id, n)


async def _spent_and_granted(o: _Org, task_id: uuid.UUID) -> tuple[int, int]:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        live = await leases_svc.live_lease(s, task_id=task_id)
    granted = 0 if live is None else int((live.expires_at - live.acquired_at).total_seconds())
    return (await _state(o, task_id)).spend.seconds, granted


async def test_spent_and_granted_never_pass_the_budget_across_possessions(
    _embedder: None,
) -> None:
    """Escalate.sym, ``HRUN_KEEPS`` and ``NO_OVERRUN``: over a sequence of a
    model's takes and ends of possession, the seconds already spent plus the
    seconds a live possession is granted stay within the budget. The first
    possession is aged by a minute and ended, so the second take is granted
    only what the first left.

    Observed failing on 2026-12-08 with ``seconds_left`` reading the budget
    without what was spent: the second take was granted the whole budget
    again.

    Escalate.sym, ``HSTEP_KEEPS``, for the end of a possession: after it
    nothing is granted and what was spent stays within the budget. Observed
    failing on 2026-12-09 with ``release`` not ending the row it found
    (verification of task afe570cd)."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _budget_seconds(o, task_id, 120)
    w = await o.worker("holder")
    budget = 120

    for _ in range(2):
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await leases_svc.acquire(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, ttl_seconds=86400
            )
        spent, granted = await _spent_and_granted(o, task_id)
        assert spent + granted <= budget, (spent, granted)
        # A minute held, planted: the application never moves a lease's start.
        as_owner(
            TaskLease.__table__.update()
            .where(TaskLease.task_id == task_id, TaskLease.released_at.is_(None))
            .values(acquired_at=TaskLease.acquired_at - dt.timedelta(seconds=60))
        )
        try:
            async with o.session(AGENT) as s:  # type: ignore[attr-defined]
                await leases_svc.release(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    task_id=task_id,
                    reason=LeaseRelease.explicit,
                    worker_id=w,
                )
        except ConflictError:
            break  # the budget is spent and the task waits: nothing more to grant
        spent, granted = await _spent_and_granted(o, task_id)
        assert granted == 0 and spent <= budget + 1, spent
