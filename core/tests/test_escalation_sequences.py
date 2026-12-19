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
    _state,
    _threshold,
    resolve,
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
from tests_helpers import contract_passed, handoff_if_owed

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


async def _to(
    o: _Org,
    task_id: uuid.UUID,
    name: str,
    who: dict[str, str] = PERSON,
    worker: uuid.UUID | None = None,
    **extra: object,
) -> None:
    """Move the task to the state called ``name`` of its own workflow, as
    ``who`` writing as ``worker`` (an agent's move names the worker that
    holds the task)."""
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
        await handoff_if_owed(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            into_state_id=sid,
            worker_id=worker,
        )
        await tasks_svc.set_state(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            expected_version=version,
            state_id=sid,
            worker_id=worker,
            **{
                **extra,
                "report": await contract_passed(s, task_id, sid, extra.get("report")),
            },  # type: ignore[arg-type]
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
                # The send-back that returns the task asks for a request.
                assert exc.params == {"reason": "request_missing"}
                await o.move(AGENT, task_id, "working", checker, report=_back("split it"))
        elif op == "person":
            await o.move(PERSON, task_id, "checking")
            await o.move(PERSON, task_id, "working")
        elif op == "threshold":
            t = rng.randint(1, 5)
            n = max(n, t)
            await _threshold(o, t)
        elif op == "resolve" and waits:
            await resolve(o, task_id)
        await _inv(o, task_id, n)


async def _set_threshold(o: _Org, project: uuid.UUID, failures: int) -> None:
    """A person sets the threshold of the workflow of ``project``."""
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await esc_svc.set_threshold(
            s,
            org_id=o.org,
            actor_id=o.user,
            workflow_id=await _workflow_of(o, project),
            failures=failures,
        )


class _Esc:
    """Escalate.sym's ``ESC f w t`` of one task, kept by the test beside the
    database: ``ct`` the send-backs counted since the task last came back,
    ``wt`` it waits for a person, and ``th[where]`` the threshold of the
    workflow of the project it is in. Each method applies one step of the
    theory to the model; ``check`` compares the model with what the code
    says after the same step was made through the services."""

    def __init__(self, o: _Org, task_id: uuid.UUID, th: dict[str, int], where: str) -> None:
        self.o, self.task_id, self.th, self.where = o, task_id, th, where
        self.ct, self.wt = 0, False
        # Rehomes out of a station where the threshold left and the one
        # arrived at give different answers: where reading the wrong one
        # shows.
        self.disagreeing_homes = 0

    def _reaches(self, threshold: int) -> bool:
        return threshold <= self.ct + 1

    def back(self) -> None:
        """``MBACK F``, or ``PBACK F``: on a task that does not wait, the
        send-back that reaches the threshold returns it and the count starts
        again, any other is counted; on a waiting task (a person's) it is
        counted and the open escalation absorbs it."""
        if not self.wt and self._reaches(self.th[self.where]):
            self.ct, self.wt = 0, True
        else:
            self.ct += 1

    def home(self, to: str, out_of_station: bool) -> None:
        """``MHOME x t``, or ``PHOME x t``: the task comes under the threshold
        of ``to``; with ``x`` it left a station unclosed, a send-back
        measured against the threshold of the workflow it LEAVES."""
        if out_of_station:
            assert not self.wt, "the test rehomes a waiting task out of no station"
            if self._reaches(self.th[self.where]) != self._reaches(self.th[to]):
                self.disagreeing_homes += 1
            self.back()
        self.where = to

    def resolve(self) -> None:
        """``PRES``: the count starts again and, with one reason open, the
        task no longer waits."""
        self.ct, self.wt = 0, False

    async def check(self) -> None:
        st = await _state(self.o, self.task_id)
        waits = await _open(self.o, self.task_id) is not None
        model = (self.ct, self.wt, self.th[self.where])
        assert (st.failures, waits, st.threshold) == model, (self.where, model)


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
async def test_agents_alone_send_a_task_back_no_more_than_the_highest_threshold_allows(
    _embedder: None, seed: int
) -> None:
    """Escalate.sym, ``AGENT_LOOP_BOUNDED``: whatever agents and people did to
    the task since it was created, a run of agents' moves from there holds
    at most ``n`` send-backs together with those already counted, and none
    at all while the task waits. ``n`` is the highest threshold a person set.

    The task lives in two projects whose workflows have checking stations
    and different thresholds, and visits a third with no station and a
    threshold of its own: an agent moving it there from a station sends the
    work back (``MHOME T t``, ``BK = 1``), measured against the threshold it
    leaves, and moving it back (``MHOME F t``) counts nothing. After every
    step the code's count, wait and threshold must be those of the theory's
    step (``_Esc``, the steps ``MSTEP_BOUND`` and ``ESC_STEP_KEEPS`` bound).

    The prefix is a seeded mixed sequence (agents' and a person's
    send-backs, an agent's rehomes out of a station, changes of threshold,
    resolutions) that opens with an agent's rehome out of the station, and
    it ends with the task in the project whose threshold
    a person sets back to ``n``: the bound is tight only when the task's own
    threshold is ``n``, which is where a send-back counted one late shows.
    If the task waits there, an agent's take is refused (the run is empty)
    and a person resolves it, another reachable state. Then agents alone,
    starting with a rehome out of the station, send the work back until an
    agent's move is refused, which must happen, and the send-backs of that
    run are counted.

    Observed failing on 2026-12-11 with ``after_check`` escalating on
    ``failures > threshold`` instead of ``>=``, for every seed: the run holds
    one send-back more than the bound (second verification of task
    afe570cd, which found the theorem named by no test that exercises it).
    Observed failing on the same day, every seed, with a waiting task not
    refused to a model (``assert_not_waiting`` answering nothing and the
    three triggers ``trg_*_waiting_guard`` disabled): the run goes on past
    the send-back that returns the task.

    Observed passing on 2026-12-12, every seed, with ``failures_since_last``
    leaving out the cause ``realigned`` and with ``after_check`` reading the
    threshold of the workflow the task arrives in (third verification of
    task afe570cd, mutants R3-ESC-REALIGNED and R3-ESC-WF): the test moved the
    task through one workflow and never out of a station by a rehome. With
    the rehomes and the step check, each break fails every seed."""
    rng = random.Random(seed)  # noqa: S311 -- a seeded sequence of operations, not a secret
    o = await _org()
    n = 4
    await _threshold(o, n)  # the default workflow's, the task's first
    th = {"hi": n, "lo": 2, "plain": 1}
    projects = {
        "hi": await _project_on(o, th["hi"], stations=True),
        "lo": await _project_on(o, th["lo"], stations=True),
        "plain": await _project_on(o, th["plain"], stations=False),
    }
    task_id = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await _rehome(o, task_id, projects["hi"])
    await _to(o, task_id, "working")
    m = _Esc(o, task_id, th, "hi")
    await m.check()

    # The agents' steps, each from a task in "working" of a project with a
    # station that the author has just taken.
    async def agent_back() -> None:
        await _to(o, task_id, "checking", AGENT, author)
        await o.take(task_id, checker)
        try:
            await _to(o, task_id, "working", AGENT, checker, report=SENT_BACK)
        except DomainError as exc:
            # The send-back that returns the task asks for a request.
            assert exc.params == {"reason": "request_missing"}
            await _to(o, task_id, "working", AGENT, checker, report=_back("split it"))
        m.back()
        await m.check()

    async def agent_out() -> None:
        await _to(o, task_id, "checking", AGENT, author)
        await _rehome(o, task_id, projects["plain"], AGENT)
        m.home("plain", out_of_station=True)
        await m.check()
        assert await _state_name(o, task_id) == "queued"
        if m.wt:
            return
        back_to = rng.choice(["hi", "lo"])
        await _rehome(o, task_id, projects[back_to], AGENT)
        m.home(back_to, out_of_station=False)
        await m.check()
        await o.take(task_id, author)
        await _to(o, task_id, "working", AGENT, author)
        await m.check()

    async def person_back_home() -> None:
        """After a resolution, a task left in the project with no station
        is moved back by a person (``PHOME F t``) and set to work."""
        if m.where == "plain":
            back_to = rng.choice(["hi", "lo"])
            await _rehome(o, task_id, projects[back_to])
            m.home(back_to, out_of_station=False)
            await _to(o, task_id, "working")
            await m.check()

    for i in range(rng.randint(3, 8)):
        # Only the steps the task admits: no agent moves a task that waits,
        # there is nothing to resolve on one that does not, and a task left
        # waiting where there is no station has nothing to send back. The
        # first is a rehome out of the station with nothing counted, where
        # the threshold left (n) and the one arrived at (1) disagree: the
        # seeds alone do not always reach such a step.
        if i == 0:
            op = "out"
        elif m.wt:
            op = rng.choice(["threshold", "resolve"] + (["person"] if m.where != "plain" else []))
        else:
            op = rng.choice(["person", "threshold", "agent", "out"])
        if op in ("agent", "out"):
            await o.take(task_id, author)
            await (agent_back if op == "agent" else agent_out)()
        elif op == "person":
            await _to(o, task_id, "checking")
            await _to(o, task_id, "working")
            m.back()
        elif op == "threshold":
            x, failures = rng.choice(["hi", "lo"]), rng.randint(1, n)
            await _set_threshold(o, projects[x], failures)
            th[x] = failures
        else:
            await resolve(o, task_id)
            m.resolve()
            await m.check()
            await person_back_home()
        await m.check()
    await _set_threshold(o, projects["hi"], n)
    th["hi"] = n

    if m.wt:
        with pytest.raises(ConflictError) as refused:
            await o.take(task_id, author)
        assert refused.value.code is MessageCode.TASK_ESCALATED
        await resolve(o, task_id)
        m.resolve()
        await person_back_home()
    if m.where != "hi":
        await _rehome(o, task_id, projects["hi"])
        m.home("hi", out_of_station=False)
    await m.check()
    start = m.ct
    assert not m.wt
    run: list[str] = []
    # n + 1 send-backs at most: one more than the bound lets a late threshold
    # show. The run starts with a rehome out of the station.
    for i in range(n + 1):
        try:
            await o.take(task_id, author)
        except ConflictError as exc:
            assert exc.code is MessageCode.TASK_ESCALATED
            break
        op = "out" if i == 0 else rng.choice(["back", "out"])
        await (agent_out if op == "out" else agent_back)()
        run.append(op)
    assert "out" in run
    assert len(run) + start <= n, (run, start, n)
    assert m.wt and await _open(o, task_id) is not None, (
        "the agents' run ended without the task waiting"
    )
    assert m.disagreeing_homes, "no rehome where the threshold left and the one arrived at differ"


@pytest.mark.parametrize(("left", "counted", "arrived"), [(2, 1, 4), (4, 1, 2), (4, 3, 2)])
async def test_an_agent_rehome_out_of_a_station_is_a_send_back_against_the_threshold_it_leaves(
    _embedder: None, left: int, counted: int, arrived: int
) -> None:
    """Escalate.sym, ``ESC_STEP_KEEPS`` and ``MSTEP_BOUND`` for the agent's
    step ``MHOME T t`` (``BK = 1``): an agent moves the task, in a checking
    station and with ``counted`` send-backs, to a project whose workflow has
    no station and another threshold. The work left the station unclosed,
    which is a send-back measured against the threshold ``left`` of the
    workflow it leaves (``TH a <= SUC (CT a)``): when that is reached the
    task waits, its count started again, otherwise it counts one more; in
    both cases it comes under the threshold ``arrived``, and ``ESC_INV``
    holds. In the first two cases the two thresholds give different
    answers; the third is the control where both escalate.

    Observed failing on 2026-12-12: the first two cases with ``after_check``
    reading the threshold of the workflow arrived in (mutant R3-ESC-WF), all
    three with ``failures_since_last`` leaving out the cause ``realigned``
    (mutant R3-ESC-REALIGNED), both found by the third verification of task
    afe570cd."""
    o = await _org()
    source = await _project_on(o, left, stations=True)
    target = await _project_on(o, arrived, stations=False)
    task_id = await o.task()
    await _rehome(o, task_id, source)
    await _to(o, task_id, "working")
    for _ in range(counted):
        await _to(o, task_id, "checking")
        await _to(o, task_id, "working")
    await _to(o, task_id, "checking")
    before = await _state(o, task_id)
    assert (before.failures, before.threshold, await _open(o, task_id)) == (counted, left, None)

    await _rehome(o, task_id, target, AGENT)
    after = await _state(o, task_id)
    waits = await _open(o, task_id) is not None
    expected = (0, arrived, True) if left <= counted + 1 else (counted + 1, arrived, False)
    assert (after.failures, after.threshold, waits) == expected
    assert await _state_name(o, task_id) == "queued"
    await _inv(o, task_id, max(left, arrived))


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
