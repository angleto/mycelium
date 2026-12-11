"""The escalation slice over sequences of operations (theory/Escalate.sym).

``test_escalation.py`` checks each operation once. These tests check what
the theory proves about creation and about any sequence: a new task starts
counted at zero and not waiting (Escalate.sym, ``ESC_CREATE_OK``); a change of
project or of threshold that takes the task out of no station keeps its
count and its wait and takes the new threshold (``HOME_KEEPS``); after every
step of a mixed sequence, a task that does not wait has counted fewer
send-backs than the highest threshold a person set (Escalate.sym,
``ESC_RUN_KEEPS``); from any state so reached, agents alone send the task back
no more times than that threshold allows, with those already counted
(``AGENT_LOOP_BOUNDED``); and what a model is granted, added to what the task
already spent, never passes its budget in seconds (``HRUN_KEEPS``,
``NO_OVERRUN``).
"""

from __future__ import annotations

import datetime as dt
import random
import uuid

import pytest
from sqlalchemy import func, select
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
from mycelium_core.i18n import MessageCode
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


async def _agents_round(o: _Org, task_id: uuid.UUID, author: uuid.UUID, checker: uuid.UUID) -> None:
    """Agents alone: the author hands the work in, the checker sends it back,
    with the proposal the send-back that returns the task asks for."""
    await o.take(task_id, author)
    await o.move(AGENT, task_id, "checking", author)
    await o.take(task_id, checker)
    try:
        await o.move(AGENT, task_id, "working", checker, report=SENT_BACK)
    except DomainError as exc:
        assert exc.params == {"reason": "proposal_missing"}
        await o.move(AGENT, task_id, "working", checker, report=_back("split it"))


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
async def test_agents_alone_send_a_task_back_no_more_than_the_highest_threshold_allows(
    _embedder: None, seed: int
) -> None:
    """Escalate.sym, ``AGENT_LOOP_BOUNDED``: whatever agents and people did to
    the task since it was created, a run of agents' moves from there holds
    at most ``n`` send-backs together with those already counted, and none
    at all while the task waits. ``n`` is the highest threshold a person set.

    The prefix is a seeded mixed sequence (agents' and a person's
    send-backs, changes of threshold, resolutions), and it ends with a person
    setting the threshold back to ``n``: the bound is tight only when the
    task's own threshold is ``n``, which is where a send-back counted one
    late shows. If the task waits there, an agent's take is refused (the
    run is empty) and a person resolves it, another reachable state. Then
    agents alone send the work back until an agent's move is refused,
    which must happen, and the send-backs of that run are counted.

    Observed failing on 2026-12-11 with ``after_check`` escalating on
    ``failures > threshold`` instead of ``>=``, for every seed: the run holds
    one send-back more than the bound (second verification of task
    afe570cd, which found the theorem named by no test that exercises it).
    Observed failing on the same day, every seed, with a waiting task not
    refused to a model (``assert_not_waiting`` answering nothing and the
    three triggers ``trg_*_waiting_guard`` disabled): the run goes on past
    the send-back that returns the task."""
    rng = random.Random(seed)  # noqa: S311 -- a seeded sequence of operations, not a secret
    o = await _org()
    n = 3
    await _threshold(o, n)
    task_id = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.move(PERSON, task_id, "working")
    for _ in range(rng.randint(3, 8)):
        waits = await _open(o, task_id) is not None
        # Only the steps the task admits: no agent moves a task that waits,
        # and there is nothing to resolve on one that does not.
        op = rng.choice(["person", "threshold", "resolve" if waits else "agent"])
        if op == "agent":
            await _agents_round(o, task_id, author, checker)
        elif op == "person":
            await o.move(PERSON, task_id, "checking")
            await o.move(PERSON, task_id, "working")
        elif op == "threshold":
            await _threshold(o, rng.randint(1, n))
        else:
            await _resolve(o, task_id)
    await _threshold(o, n)

    if await _open(o, task_id) is not None:
        with pytest.raises(ConflictError) as refused:
            await o.take(task_id, author)
        assert refused.value.code is MessageCode.TASK_ESCALATED
        await _resolve(o, task_id)
    start = await _state(o, task_id)
    assert await _open(o, task_id) is None
    sent_back = 0
    # n + 1 rounds at most: one more than the bound lets a late threshold show.
    for _ in range(n + 1):
        try:
            await o.take(task_id, author)
        except ConflictError as exc:
            assert exc.code is MessageCode.TASK_ESCALATED
            break
        await o.move(AGENT, task_id, "checking", author)
        await o.take(task_id, checker)
        try:
            await o.move(AGENT, task_id, "working", checker, report=SENT_BACK)
        except DomainError as exc:
            assert exc.params == {"reason": "proposal_missing"}
            await o.move(AGENT, task_id, "working", checker, report=_back("split it"))
        sent_back += 1
    assert sent_back + start.failures <= n, (sent_back, start.failures, n)
    assert await _open(o, task_id) is not None, "the agents' run ended without the task waiting"


async def _spent_and_granted(o: _Org, task_id: uuid.UUID) -> tuple[int, int]:
    """The seconds spent and the seconds a live possession still holds, both
    read at the database's one ``now()`` of a single transaction.

    ``escalations.spent`` counts a live possession up to now, so what it
    still holds is from now to its deadline, not from its take: adding the
    whole grant counted the time already held twice, and the sum passed the
    budget by the seconds elapsed since the take. Observed failing that way
    on 2026-12-11 (62 + 59 over 120) under the load of a parallel run,
    third round of task afe570cd; the code was not at fault."""
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        live = await leases_svc.live_lease(s, task_id=task_id)
        now = (await s.execute(select(func.now()))).scalar_one()
        spent = (await esc_svc.spent(s, task_id=task_id)).seconds
    held = 0 if live is None else max(0, int((live.expires_at - now).total_seconds()))
    return spent, held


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
