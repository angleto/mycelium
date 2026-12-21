"""Possession of a task, against the database, with real concurrency.

Three failures were reported from a workspace running fifteen agent
sessions at once, and they are one absence seen from three angles: two
sessions take the same task, a session moves a task on and keeps working
on it, a session dies and its task is held forever. Migration 0017 says
why the answer is a lease; this file is what makes the answer checkable.

**The test that carries the weight is the concurrent one**, and it is
concurrent for a reason that is not thoroughness. Every part of this
mechanism passes a sequential test trivially: call pull, get a task, call
pull again, get another one. The failure it exists to prevent only
appears when two callers are inside the choose-then-take window at the
same time, which means two sessions, two transactions, and both in flight
at once. A sequential test of a queue proves the queue can hand out
tasks, not that it can hand out each one once.

The others pin the two consequences that are easy to implement halfway:
that moving a task to another state ENDS the possession (not merely
records something), and that an expired holder does not get to come back
and write over whoever holds the task now.

The last section calls the MCP tools rather than the service. Everything
before it passes a holder that is already a ``UUID``; the tools take it
as an optional string, and that conversion is where a caller who never
took a lease -- the UI, the CLI, every agent session today -- was being
refused.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Awaitable, Callable, Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import select, text

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ConflictError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.task_lease import LeaseRelease, TaskLease
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.auth import signup
from mycelium_core.services.memberships import add_member
from mycelium_mcp.gateway import execute_tool
from mycelium_mcp.server import _PRINCIPAL


@pytest.fixture
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(s, email=_email(), password="pw-strong-123", org_name="POSSESS")
    return r.org_id, r.user_id


async def _states(org: uuid.UUID, user: uuid.UUID) -> dict[str, uuid.UUID]:
    """A workflow with a CHECKING station, made for this test.

    The seeded default has three stations (todo, in_progress, done) and
    no intermediate one, while the workspace these failures came from has
    a fourth where finished work waits to be checked. The mechanism under
    test is about handing possession over at a non-terminal station, so
    the test builds the workflow it needs and makes it the default.

    Building it rather than assuming it is also the stronger test. The
    service never names a state, on the grounds that the workflow is
    configuration a project can override; a test that read the shipped
    names back would agree with that claim without ever exercising it.
    """
    async with tenant_session(str(org), str(user)) as s:
        w = await wf_svc.create_workflow(
            s,
            org_id=org,
            actor_id=user,
            name=f"stations-{uuid.uuid4().hex[:8]}",
            states=[
                wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
                wf_svc.StateSpec(name="working", ord=1),
                # A checking station: the queue skips the author of the
                # round's work only where the check happens (docs/adr/0102).
                wf_svc.StateSpec(name="checking", ord=2, checks_work=True),
                wf_svc.StateSpec(name="closed", ord=3, is_terminal=True),
            ],
            transitions=[
                ("queued", "working"),
                ("working", "checking"),
                ("checking", "closed"),
                ("checking", "queued"),
            ],
        )
        await wf_svc.set_default_workflow(s, org_id=org, actor_id=user, workflow_id=w.id)
        rows = (
            (await s.execute(select(WorkflowState).where(WorkflowState.workflow_id == w.id)))
            .scalars()
            .all()
        )
    return {r.name: r.id for r in rows}


async def _worker(org: uuid.UUID, user: uuid.UUID, label: str, **who: str) -> uuid.UUID:
    """A working session, minted by the server.

    The tests call this instead of inventing a string, which is the
    change the whole mechanism turns on: an id the caller chooses can
    collide by accident, and two sessions that collide would each read as
    the holder of the other's lease. The label is only for a human
    reading a failure.
    """
    # A worker answers only to the credential that opened it, so a test
    # that acts under a token opens the worker under that token.
    async with tenant_session(str(org), str(user), **who) as s:  # type: ignore[arg-type]
        w = await workers_svc.open_worker(s, org_id=org, actor_id=user, label=label)
        return w.id


async def _make_tasks(org: uuid.UUID, user: uuid.UUID, n: int) -> list[uuid.UUID]:
    out: list[uuid.UUID] = []
    async with tenant_session(str(org), str(user)) as s:
        for i in range(n):
            t = await tasks_svc.create_task(s, org_id=org, actor_id=user, title=f"task-{i}")
            out.append(t.id)
    return out


async def _lease_rows(org: uuid.UUID, user: uuid.UUID, task_id: uuid.UUID) -> list[TaskLease]:
    async with tenant_session(str(org), str(user)) as s:
        return list(
            (
                await s.execute(
                    select(TaskLease)
                    .where(TaskLease.task_id == task_id)
                    .order_by(TaskLease.acquired_at)
                )
            )
            .scalars()
            .all()
        )


async def test_two_workers_pulling_at_once_get_two_different_tasks(_embedder: None) -> None:
    """The one that matters, and the reason it is written concurrently.

    Ten tasks, ten pullers, all released into the same station at the
    same moment with their own sessions. The assertion is not "everyone
    got something" but "no task was handed to two workers", which is the
    only statement that distinguishes this mechanism from the
    list-then-transition it replaces: that one also hands everybody a
    task, it just hands several of them the same one.
    """
    org, user = await _org()
    states = await _states(org, user)
    queued, working = states["queued"], states["working"]
    await _make_tasks(org, user, 10)

    async def worker(wid: uuid.UUID) -> uuid.UUID | None:
        async with tenant_session(str(org), str(user)) as s:
            try:
                task, _lease = await leases_svc.pull(
                    s,
                    org_id=org,
                    actor_id=user,
                    state_id=queued,
                    worker_id=wid,
                    transition_to=working,
                )
            except NotFoundError:
                return None
            return task.id

    ids = [await _worker(org, user, f"w{i}") for i in range(10)]
    got = await asyncio.gather(*(worker(w) for w in ids))
    taken = [t for t in got if t is not None]

    # Every worker got work: ten unheld tasks, ten pullers.
    assert len(taken) == 10
    # And no task went to two of them. This is the assertion.
    assert len(set(taken)) == len(taken)


async def test_concurrent_pull_without_a_transition_still_hands_each_task_once(
    _embedder: None,
) -> None:
    """The checking station's path, which has no version gate under it.

    Measured, because the first version of this file did not have this
    test and the one above passes for the wrong reason without it. Remove
    the row lock and the test above still fails -- but it fails on a
    stale-version conflict raised by the transition, which is
    ``set_state``'s existing gate doing the catching, not possession. A
    puller that takes a task WITHOUT moving it runs no such gate: it is
    the predicate, the insert, and nothing else.

    That is the station where work waits to be checked, which is exactly
    the queue the sessions here pull from without transitioning, so it is
    the case least protected by what was already there.
    """
    org, user = await _org()
    states = await _states(org, user)
    ids = await _make_tasks(org, user, 6)
    async with tenant_session(str(org), str(user)) as s:
        for tid in ids:
            t = await tasks_svc.get_task(s, org_id=org, task_id=tid)
            v = await tasks_svc.set_state(
                s,
                org_id=org,
                actor_id=user,
                task_id=tid,
                expected_version=t.version,
                state_id=states["working"],
            )
            await tasks_svc.set_state(
                s,
                org_id=org,
                actor_id=user,
                task_id=tid,
                expected_version=v,
                state_id=states["checking"],
            )

    async def checker(wid: uuid.UUID) -> uuid.UUID | None:
        async with tenant_session(str(org), str(user)) as s:
            try:
                task, _ = await leases_svc.pull(
                    s, org_id=org, actor_id=user, state_id=states["checking"], worker_id=wid
                )
            except NotFoundError:
                return None
            return task.id

    cids = [await _worker(org, user, f"c{i}") for i in range(6)]
    got = await asyncio.gather(*(checker(w) for w in cids))
    taken = [t for t in got if t is not None]
    assert len(taken) == 6
    assert len(set(taken)) == len(taken)


async def test_a_second_worker_cannot_take_what_is_already_held(_embedder: None) -> None:
    """And the refusal names the deadline, so the caller can choose
    between waiting and moving on rather than just retrying.

    theory/Close.sym, ``UNDER_OWN_ONLY``: observed failing on 2026-12-08 with Holder.holds
    matching any worker to a worker's lease.
    """
    org, user = await _org()
    (task_id,) = await _make_tasks(org, user, 1)
    w1_w = await _worker(org, user, "w1")
    w2_w = await _worker(org, user, "w2")

    async with tenant_session(str(org), str(user)) as s:
        first = await leases_svc.acquire(
            s, org_id=org, actor_id=user, task_id=task_id, worker_id=w1_w
        )
    assert first.holder_worker_id == w1_w

    async with tenant_session(str(org), str(user)) as s:
        with pytest.raises(ConflictError) as err:
            await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task_id, worker_id=w2_w)
    assert "expires_at" in err.value.params


async def test_a_second_worker_cannot_renew_what_another_holds(_embedder: None) -> None:
    """A renewal is work under the lease, and only the holder works under
    it: another worker renewing it is refused, with the holder's fence too,
    and the deadline stays where the holder left it.

    theory/Close.sym, ``UNDER_OWN_ONLY``, for ``renew``: observed failing on
    2026-12-09 with renew not asking ``Holder.holds``, the intruder's
    renewal extending the holder's lease (verification of task afe570cd).
    """
    org, user = await _org()
    (task_id,) = await _make_tasks(org, user, 1)
    holder_w = await _worker(org, user, "holder")
    tok = {"actor_kind": "mcp_token", "actor_subject_id": str(uuid.uuid4())}
    intruder_w = await _worker(org, user, "intruder", **tok)

    async with tenant_session(str(org), str(user)) as s:
        held = await leases_svc.acquire(
            s, org_id=org, actor_id=user, task_id=task_id, worker_id=holder_w, ttl_seconds=60
        )
        lease_id, fence, deadline = held.id, int(held.fence), held.expires_at

    for presented in (None, fence):
        async with tenant_session(str(org), str(user), **tok) as s:
            with pytest.raises(ConflictError) as err:
                await leases_svc.renew(
                    s,
                    org_id=org,
                    actor_id=user,
                    task_id=task_id,
                    worker_id=intruder_w,
                    ttl_seconds=3600,
                    fence=presented,
                )
        assert err.value.code == MessageCode.LEASE_NOT_HELD

    async with tenant_session(str(org), str(user)) as s:
        live = await leases_svc.live_lease(s, task_id=task_id)
    assert live is not None
    assert (live.id, live.holder_worker_id, live.expires_at) == (lease_id, holder_w, deadline)


async def test_re_acquiring_your_own_lease_extends_it_instead_of_failing(
    _embedder: None,
) -> None:
    """A session whose reply was lost to a timeout has to be able to
    retry without first finding out whether the call landed."""
    org, user = await _org()
    (task_id,) = await _make_tasks(org, user, 1)
    w1_w = await _worker(org, user, "w1")

    async with tenant_session(str(org), str(user)) as s:
        first = await leases_svc.acquire(
            s, org_id=org, actor_id=user, task_id=task_id, worker_id=w1_w, ttl_seconds=120
        )
        first_id, first_deadline = first.id, first.expires_at
    async with tenant_session(str(org), str(user)) as s:
        again = await leases_svc.acquire(
            s, org_id=org, actor_id=user, task_id=task_id, worker_id=w1_w, ttl_seconds=600
        )
    assert again.id == first_id
    assert again.expires_at > first_deadline


async def test_moving_a_task_to_another_state_releases_the_possession(
    _embedder: None,
) -> None:
    """The reported symptom, as a mechanism.

    An agent that moves a task to the checking station and carries on
    working was described as a discipline problem. It is not: it had
    nothing to hand back, because possession did not exist. Here the
    transition ends it, and the worker's next write to the task is
    refused with a code that says why -- which is the difference between
    a rule written in a workflow description and a rule.
    """
    org, user = await _org()
    states = await _states(org, user)
    await _make_tasks(org, user, 1)
    implementer_w = await _worker(org, user, "implementer")

    async with tenant_session(str(org), str(user)) as s:
        task, lease = await leases_svc.pull(
            s,
            org_id=org,
            actor_id=user,
            state_id=states["queued"],
            worker_id=implementer_w,
            transition_to=states["working"],
        )
        task_id, version = task.id, task.version
    assert lease.state_id == states["working"]

    async with tenant_session(str(org), str(user)) as s:
        await tasks_svc.set_state(
            s,
            org_id=org,
            actor_id=user,
            task_id=task_id,
            expected_version=version,
            state_id=states["checking"],
            worker_id=implementer_w,
        )

    # Two rows: the pull is a take in ``queued`` and a move to ``working``,
    # recorded as this worker's handoff like any other move it makes, and
    # then the lease it held in ``working``.
    rows = {r.state_id: r for r in await _lease_rows(org, user, task_id)}
    assert set(rows) == {states["queued"], states["working"]}
    assert rows[states["queued"]].release_reason == LeaseRelease.handoff.value
    held = rows[states["working"]]
    assert held.released_at is not None
    # ``handoff`` and not ``done``: a reader asking what this worker
    # passed on for checking must not be answered with work it finished.
    assert held.release_reason == LeaseRelease.handoff.value

    # And it really is gone: renewing it now says so rather than
    # quietly succeeding.
    async with tenant_session(str(org), str(user)) as s:
        with pytest.raises(ConflictError):
            await leases_svc.renew(
                s, org_id=org, actor_id=user, task_id=task_id, worker_id=implementer_w
            )


async def test_the_checker_is_not_the_worker_who_handed_the_task_over(
    _embedder: None,
) -> None:
    """The workflow's own description of the checking station says the
    check is done by somebody other than whoever did the work. This is
    that sentence as a predicate, and the test runs both halves: the
    author is skipped, and somebody else gets the task."""
    org, user = await _org()
    states = await _states(org, user)
    await _make_tasks(org, user, 1)
    implementer_w = await _worker(org, user, "implementer")
    checker_w = await _worker(org, user, "checker")

    async with tenant_session(str(org), str(user)) as s:
        task, _ = await leases_svc.pull(
            s,
            org_id=org,
            actor_id=user,
            state_id=states["queued"],
            worker_id=implementer_w,
            transition_to=states["working"],
        )
        task_id, version = task.id, task.version
    async with tenant_session(str(org), str(user)) as s:
        await tasks_svc.set_state(
            s,
            org_id=org,
            actor_id=user,
            task_id=task_id,
            expected_version=version,
            state_id=states["checking"],
            worker_id=implementer_w,
        )

    async with tenant_session(str(org), str(user)) as s:
        with pytest.raises(NotFoundError):
            await leases_svc.pull(
                s,
                org_id=org,
                actor_id=user,
                state_id=states["checking"],
                worker_id=implementer_w,
                exclude_own_handoffs=True,
            )

    async with tenant_session(str(org), str(user)) as s:
        checked, _ = await leases_svc.pull(
            s,
            org_id=org,
            actor_id=user,
            state_id=states["checking"],
            worker_id=checker_w,
            exclude_own_handoffs=True,
        )
    assert checked.id == task_id


async def test_an_expired_lease_is_reclaimed_and_the_old_holder_is_fenced_out(
    _embedder: None,
) -> None:
    """The dead-session backstop, plus the thing that makes reclaiming
    safe: a holder that comes back carries a fence that no longer
    matches, so it is refused instead of extending a possession that is
    now somebody else's."""
    org, user = await _org()
    (task_id,) = await _make_tasks(org, user, 1)
    dead_w = await _worker(org, user, "dead")
    alive_w = await _worker(org, user, "alive")

    async with tenant_session(str(org), str(user)) as s:
        dead = await leases_svc.acquire(
            s, org_id=org, actor_id=user, task_id=task_id, worker_id=dead_w, ttl_seconds=60
        )
        dead_fence = int(dead.fence)
        # Reach past the TTL clamp by moving the deadline directly: the
        # alternative is sleeping for the minimum TTL, and a test that
        # sleeps a minute is a test nobody runs.
        dead.expires_at = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)

    async with tenant_session(str(org), str(user)) as s:
        reclaimed = await leases_svc.sweep_expired(s)
    assert reclaimed == [task_id]

    async with tenant_session(str(org), str(user)) as s:
        fresh = await leases_svc.acquire(
            s, org_id=org, actor_id=user, task_id=task_id, worker_id=alive_w
        )
    assert int(fresh.fence) > dead_fence

    async with tenant_session(str(org), str(user)) as s:
        with pytest.raises(ConflictError):
            await leases_svc.renew(
                s,
                org_id=org,
                actor_id=user,
                task_id=task_id,
                worker_id=dead_w,
                fence=dead_fence,
            )


async def test_the_sweep_writes_every_release_into_the_activity_log(
    _embedder: None,
) -> None:
    """ADR-0063 promises that every acquire and release is in the activity
    log. The sweep is the one release nobody asked for, so it is the one a
    person most needs to find afterwards: which session died, holding what,
    and when its deadline passed."""
    org, user = await _org()
    (task_id,) = await _make_tasks(org, user, 1)
    dead_w = await _worker(org, user, "dead")

    async with tenant_session(str(org), str(user)) as s:
        dead = await leases_svc.acquire(
            s, org_id=org, actor_id=user, task_id=task_id, worker_id=dead_w, ttl_seconds=60
        )
        lease_id = dead.id
        deadline = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
        dead.expires_at = deadline

    async with tenant_session(str(org), str(user), actor_kind="system") as s:
        assert await leases_svc.sweep_expired(s) == [task_id]

    async with tenant_session(str(org), str(user)) as s:
        rows = (
            (
                await s.execute(
                    select(ActivityLog).where(
                        ActivityLog.entity == "task_lease",
                        ActivityLog.entity_id == lease_id,
                        ActivityLog.action == "release",
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    row = rows[0]
    assert row.actor_kind == "system"
    assert row.actor_id is None
    assert row.diff is not None
    assert row.diff["task_id"] == str(task_id)
    assert row.diff["reason"] == LeaseRelease.expired.value
    assert row.diff["holder_worker_id"] == str(dead_w)
    assert dt.datetime.fromisoformat(row.diff["expired_at"]) == deadline


async def _release_rows(org: uuid.UUID, user: uuid.UUID, lease_id: uuid.UUID) -> list[ActivityLog]:
    async with tenant_session(str(org), str(user)) as s:
        return list(
            (
                await s.execute(
                    select(ActivityLog).where(
                        ActivityLog.entity == "task_lease",
                        ActivityLog.entity_id == lease_id,
                        ActivityLog.action == "release",
                    )
                )
            )
            .scalars()
            .all()
        )


async def _expired_lease(
    org: uuid.UUID, user: uuid.UUID, task_id: uuid.UUID, label: str
) -> tuple[uuid.UUID, uuid.UUID, dt.datetime]:
    """A lease whose holder stopped answering: (lease, worker, deadline)."""
    w = await _worker(org, user, label)
    async with tenant_session(str(org), str(user)) as s:
        lease = await leases_svc.acquire(
            s, org_id=org, actor_id=user, task_id=task_id, worker_id=w, ttl_seconds=60
        )
        deadline = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
        lease.expires_at = deadline
        return lease.id, w, deadline


def _assert_expiry_row(
    rows: list[ActivityLog], task_id: uuid.UUID, worker: uuid.UUID, deadline: dt.datetime
) -> None:
    assert len(rows) == 1
    row = rows[0]
    assert row.actor_id is None
    assert row.diff is not None
    assert row.diff["task_id"] == str(task_id)
    assert row.diff["reason"] == LeaseRelease.expired.value
    assert row.diff["holder_worker_id"] == str(worker)
    assert dt.datetime.fromisoformat(row.diff["expired_at"]) == deadline


async def test_a_lease_reclaimed_by_the_next_holder_is_logged_like_the_sweep(
    _embedder: None,
) -> None:
    """Whether the sweep or the next session reaches a dead lease first is
    timing. The activity log must say the same thing either way, so the
    release written when ``acquire`` finds the lease expired has the same
    shape as the sweep's, beside the new holder's own ``acquire`` row."""
    org, user = await _org()
    (task_id,) = await _make_tasks(org, user, 1)
    lease_id, dead_w, deadline = await _expired_lease(org, user, task_id, "dead")
    next_w = await _worker(org, user, "next")

    async with tenant_session(str(org), str(user)) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task_id, worker_id=next_w)

    _assert_expiry_row(await _release_rows(org, user, lease_id), task_id, dead_w, deadline)


async def test_a_lease_reclaimed_by_a_pull_is_logged_like_the_sweep(_embedder: None) -> None:
    """The same reclaim, reached from the queue instead of by name."""
    org, user = await _org()
    (task_id,) = await _make_tasks(org, user, 1)
    lease_id, dead_w, deadline = await _expired_lease(org, user, task_id, "dead")
    next_w = await _worker(org, user, "next")

    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.get_task(s, org_id=org, task_id=task_id)
        pulled, _ = await leases_svc.pull(
            s, org_id=org, actor_id=user, state_id=task.state_id, worker_id=next_w
        )
        assert pulled.id == task_id

    _assert_expiry_row(await _release_rows(org, user, lease_id), task_id, dead_w, deadline)


async def test_a_lease_taken_over_by_the_owner_is_logged_for_the_one_interrupted(
    _embedder: None,
) -> None:
    """``acquire(preempt=True)`` ends a live lease that is not the caller's.
    The interrupted holder's lease gets its own release row, with the owner
    as the actor and ``preempted`` as the reason, not only the owner's
    ``acquire``."""
    org, user = await _org()
    (task_id,) = await _make_tasks(org, user, 1)
    first_w = await _worker(org, user, "first")
    owner_w = await _worker(org, user, "owner")

    async with tenant_session(str(org), str(user)) as s:
        first = await leases_svc.acquire(
            s, org_id=org, actor_id=user, task_id=task_id, worker_id=first_w
        )
        first_id = first.id
    async with tenant_session(str(org), str(user)) as s:
        await leases_svc.acquire(
            s, org_id=org, actor_id=user, task_id=task_id, worker_id=owner_w, preempt=True
        )

    rows = await _release_rows(org, user, first_id)
    assert len(rows) == 1
    assert rows[0].actor_id == user
    assert rows[0].diff is not None
    assert rows[0].diff["reason"] == LeaseRelease.preempted.value


async def test_two_sweeps_at_once_log_each_release_once(_embedder: None) -> None:
    """Worker replicas sweep concurrently. Both read the same expired rows;
    only the one whose UPDATE took a row may log it, or the log counts each
    dead session twice.

    The overlap is forced rather than hoped for: the first sweep keeps its
    transaction open until the second is seen waiting on its row locks, so
    the second has read the rows as unreleased and then loses every one."""
    org, user = await _org()
    task_ids = await _make_tasks(org, user, 4)
    lease_ids = [
        (await _expired_lease(org, user, t, f"dead-{i}"))[0] for i, t in enumerate(task_ids)
    ]

    async def second_sweep() -> list[uuid.UUID]:
        async with tenant_session(str(org), str(user), actor_kind="system") as s:
            return await leases_svc.sweep_expired(s)

    async def waiting_on_a_lock() -> bool:
        async with admin_session() as s:
            n = (
                await s.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE wait_event_type = 'Lock' AND query ILIKE 'UPDATE task_leases%'"
                    )
                )
            ).scalar_one()
        return int(n) > 0

    async with tenant_session(str(org), str(user), actor_kind="system") as s:
        first = await leases_svc.sweep_expired(s)
        second = asyncio.create_task(second_sweep())
        for _ in range(200):
            if await waiting_on_a_lock():
                break
            await asyncio.sleep(0.02)
        else:
            second.cancel()
            pytest.fail("the second sweep never waited on the first one's locks")
    assert sorted(first) == sorted(task_ids)
    assert await second == []
    for lid in lease_ids:
        assert len(await _release_rows(org, user, lid)) == 1


async def _a_lease_lock_is_awaited() -> bool:
    async with admin_session() as s:
        n = (
            await s.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock' AND query ILIKE 'UPDATE task_leases%'"
                )
            )
        ).scalar_one()
    return int(n) > 0


async def _after_an_uncommitted_sweep(
    org: uuid.UUID, user: uuid.UUID, second: Callable[[], Awaitable[object]]
) -> object:
    """Run ``second`` while a sweep holds the lease rows it released, and
    commit the sweep only once ``second`` is seen waiting on those rows: the
    interleaving in which the second path read the lease as live and then
    writes it after the sweep's release is already final."""
    async with tenant_session(str(org), str(user), actor_kind="system") as s:
        assert await leases_svc.sweep_expired(s)
        pending = asyncio.create_task(second())
        for _ in range(200):
            if await _a_lease_lock_is_awaited():
                break
            await asyncio.sleep(0.02)
        else:
            pending.cancel()
            pytest.fail("the second path never waited on the sweep's row lock")
    return await pending


async def test_a_reclaim_racing_the_sweep_logs_the_release_once(_embedder: None) -> None:
    """The sweep releases an expired lease while another session, which
    read it as unreleased, is reclaiming it to take the task. One release,
    one activity row; the new holder still gets its lease."""
    org, user = await _org()
    (task_id,) = await _make_tasks(org, user, 1)
    lease_id, dead_w, deadline = await _expired_lease(org, user, task_id, "dead")
    next_w = await _worker(org, user, "next")

    async def reclaim() -> TaskLease:
        async with tenant_session(str(org), str(user)) as s:
            return await leases_svc.acquire(
                s, org_id=org, actor_id=user, task_id=task_id, worker_id=next_w
            )

    taken = await _after_an_uncommitted_sweep(org, user, reclaim)
    assert isinstance(taken, TaskLease) and taken.holder_worker_id == next_w
    _assert_expiry_row(await _release_rows(org, user, lease_id), task_id, dead_w, deadline)


async def test_a_worker_closing_while_the_sweep_runs_logs_each_release_once(
    _embedder: None,
) -> None:
    """Closing a worker gives back what it holds; if the sweep got there
    first, the close frees nothing, logs nothing and does not report the
    task as freed by it."""
    org, user = await _org()
    (task_id,) = await _make_tasks(org, user, 1)
    lease_id, dead_w, deadline = await _expired_lease(org, user, task_id, "dead")

    async def close() -> list[uuid.UUID]:
        async with tenant_session(str(org), str(user)) as s:
            _w, freed = await workers_svc.close_worker(
                s, org_id=org, actor_id=user, worker_id=dead_w
            )
            return freed

    freed = await _after_an_uncommitted_sweep(org, user, close)
    assert freed == []
    _assert_expiry_row(await _release_rows(org, user, lease_id), task_id, dead_w, deadline)


async def test_a_holder_giving_back_a_lease_the_sweep_just_ended_changes_nothing(
    _embedder: None,
) -> None:
    """The holder releases a lease whose deadline has passed, while the sweep
    is releasing it. The sweep's release stands: one row, reason ``expired``,
    and the lease row is not rewritten to ``explicit``."""
    org, user = await _org()
    (task_id,) = await _make_tasks(org, user, 1)
    lease_id, dead_w, deadline = await _expired_lease(org, user, task_id, "late")

    async def give_back() -> TaskLease | None:
        async with tenant_session(str(org), str(user)) as s:
            return await leases_svc.release(
                s,
                org_id=org,
                actor_id=user,
                task_id=task_id,
                reason=LeaseRelease.explicit,
                worker_id=dead_w,
            )

    assert await _after_an_uncommitted_sweep(org, user, give_back) is None
    _assert_expiry_row(await _release_rows(org, user, lease_id), task_id, dead_w, deadline)
    async with tenant_session(str(org), str(user)) as s:
        row = await s.get(TaskLease, lease_id)
        assert row is not None and row.release_reason == LeaseRelease.expired.value


async def test_a_task_nobody_holds_is_still_movable_by_anybody(_embedder: None) -> None:
    """Possession constrains only what it covers.

    Every path that predates it -- the web UI, the CLI, the scheduler, an
    agent that never took a lease -- has to keep working, and a lease
    nobody took covers nothing. This is the test that would catch a
    version of the hook that made ``set_state`` require a lease.
    """
    org, user = await _org()
    states = await _states(org, user)
    (task_id,) = await _make_tasks(org, user, 1)

    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.get_task(s, org_id=org, task_id=task_id)
        await tasks_svc.set_state(
            s,
            org_id=org,
            actor_id=user,
            task_id=task_id,
            expected_version=task.version,
            state_id=states["working"],
        )

    async with tenant_session(str(org), str(user)) as s:
        moved = await tasks_svc.get_task(s, org_id=org, task_id=task_id)
    assert moved.state_id == states["working"]
    assert await _lease_rows(org, user, task_id) == []


async def test_an_agent_credential_cannot_move_a_task_another_worker_holds(
    _embedder: None,
) -> None:
    """The other half of the rule, and the half that was inert.

    The exemption that lets somebody unstick a workspace was written as
    ``task.owner_id == actor_id``. In a workspace where one person owns
    every task and every agent authenticates as that person, that
    exempts the agents too, and the rule protected nothing. It is now
    narrowed by actor kind: an agent credential never takes the
    exemption, whoever it authenticates as.

    Run under an ``mcp_token`` actor, which is what an agent session is,
    against a task the same user owns. Before the narrowing this passed
    the move through; it now refuses it and names the deadline.

    theory/Close.sym, ``UNDER_OWN_ONLY``: observed failing on 2026-12-08 with Holder.holds
    matching any worker to a worker's lease.
    """
    org, user = await _org()
    states = await _states(org, user)
    (task_id,) = await _make_tasks(org, user, 1)
    holder_w = await _worker(org, user, "holder")
    tok = {"actor_kind": "mcp_token", "actor_subject_id": str(uuid.uuid4())}
    intruder_w = await _worker(org, user, "intruder", **tok)

    async with tenant_session(str(org), str(user)) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task_id, worker_id=holder_w)
        task = await tasks_svc.get_task(s, org_id=org, task_id=task_id)
        version = task.version

    async with tenant_session(str(org), str(user), **tok) as s:
        with pytest.raises(ConflictError) as err:
            await tasks_svc.set_state(
                s,
                org_id=org,
                actor_id=user,
                task_id=task_id,
                expected_version=version,
                state_id=states["working"],
                worker_id=intruder_w,
            )
    assert "expires_at" in err.value.params

    # And the holder still holds it: a refused move changes nothing.
    rows = await _lease_rows(org, user, task_id)
    assert len(rows) == 1
    assert rows[0].released_at is None


async def test_the_person_can_still_unstick_a_task_an_agent_is_holding(
    _embedder: None,
) -> None:
    """The exemption that survives the narrowing, and the reason it has
    to: without it a workspace whose agent died waits out the deadline
    before anybody can touch the task, and a human looking at a stuck
    board has no lever.

    Same task, same holder, same foreign worker id. The only difference
    from the test above is the actor kind, which is the whole point.
    """
    org, user = await _org()
    states = await _states(org, user)
    (task_id,) = await _make_tasks(org, user, 1)
    holder_w = await _worker(org, user, "holder")

    async with tenant_session(str(org), str(user)) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task_id, worker_id=holder_w)
        task = await tasks_svc.get_task(s, org_id=org, task_id=task_id)
        version = task.version

    async with tenant_session(str(org), str(user)) as s:
        await tasks_svc.set_state(
            s,
            org_id=org,
            actor_id=user,
            task_id=task_id,
            expected_version=version,
            state_id=states["working"],
        )

    rows = await _lease_rows(org, user, task_id)
    # The person took it back: the holder handed nothing over, and recording
    # it as the holder's handoff would let the close guard read a handover
    # nobody made.
    assert rows[0].release_reason == LeaseRelease.preempted.value


async def test_a_worker_that_is_shut_down_frees_its_tasks_at_once(_embedder: None) -> None:
    """The first of the two recovery paths, and the fast one.

    A session being stopped is the case where the system KNOWS the work
    has ended, so making its tasks wait out a deadline would be holding a
    lock for no reason. Closing gives them back in the same call, and
    another worker can take them immediately.
    """
    org, user = await _org()
    states = await _states(org, user)
    ids = await _make_tasks(org, user, 2)
    leaving = await _worker(org, user, "leaving")
    arriving = await _worker(org, user, "arriving")

    async with tenant_session(str(org), str(user)) as s:
        for tid in ids:
            await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=tid, worker_id=leaving)

    async with tenant_session(str(org), str(user)) as s:
        worker, freed = await workers_svc.close_worker(
            s, org_id=org, actor_id=user, worker_id=leaving
        )
    assert worker.closed_at is not None
    assert sorted(freed) == sorted(ids)

    # Free means free: somebody else takes one without waiting.
    async with tenant_session(str(org), str(user)) as s:
        taken, _ = await leases_svc.pull(
            s, org_id=org, actor_id=user, state_id=states["queued"], worker_id=arriving
        )
    assert taken.id in ids

    # And a closed worker cannot take anything more: it has announced it
    # is gone, and a lease under it would have nobody to renew it.
    async with tenant_session(str(org), str(user)) as s:
        with pytest.raises(NotFoundError):
            await leases_svc.acquire(
                s, org_id=org, actor_id=user, task_id=ids[1], worker_id=leaving
            )


async def test_a_worker_that_dies_frees_its_tasks_without_anybody_asking(
    _embedder: None,
) -> None:
    """The second recovery path, and the one that must need nobody.

    A session that is killed calls nothing. What frees its work is the
    deadline plus the sweep, and this runs the whole way through: the
    task is held, the holder goes silent, the sweep reclaims, another
    worker takes it. No human anywhere in it.

    The deadline is moved directly rather than waited out. The TTL clamp
    has a floor of a minute and a test that sleeps a minute is a test
    nobody runs, so what is simulated is the passage of time and nothing
    else.
    """
    org, user = await _org()
    states = await _states(org, user)
    (task_id,) = await _make_tasks(org, user, 1)
    killed = await _worker(org, user, "killed")
    successor = await _worker(org, user, "successor")

    async with tenant_session(str(org), str(user)) as s:
        task, lease = await leases_svc.pull(
            s,
            org_id=org,
            actor_id=user,
            state_id=states["queued"],
            worker_id=killed,
            transition_to=states["working"],
        )
        assert task.id == task_id
        lease.expires_at = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)

    # Nobody calls anything on behalf of the dead session. The worker row
    # is still open -- it never got to say otherwise -- and that is
    # exactly the state the sweep has to cope with.
    async with tenant_session(str(org), str(user)) as s:
        reclaimed = await leases_svc.sweep_expired(s)
    assert reclaimed == [task_id]

    async with tenant_session(str(org), str(user)) as s:
        rows = await workers_svc.list_workers(s, org_id=org)
    assert killed in [w.id for w in rows], "the sweep frees the work, not the session"

    # The task stayed where the dead session left it, which is the truth
    # about how far it got, and it is takeable again.
    async with tenant_session(str(org), str(user)) as s:
        again = await tasks_svc.get_task(s, org_id=org, task_id=task_id)
        assert again.state_id == states["working"]
        retaken, _ = await leases_svc.pull(
            s, org_id=org, actor_id=user, state_id=states["working"], worker_id=successor
        )
    assert retaken.id == task_id


async def test_the_refusal_names_who_is_holding_it_and_until_when(_embedder: None) -> None:
    """The message a person actually meets, and the reason it carries
    params.

    A refused write is exactly the moment a caller has no second round
    trip to spend finding out who blocked it. Before this the refusal
    said "another worker" and the interface showed the generic conflict
    sentence, which tells a person to reload -- round a loop that cannot
    terminate, because reloading changes nothing about who holds it.
    """
    org, user = await _org()
    states = await _states(org, user)
    (task_id,) = await _make_tasks(org, user, 1)
    holder_w = await _worker(org, user, "verify-3")
    tok = {"actor_kind": "mcp_token", "actor_subject_id": str(uuid.uuid4())}
    other_w = await _worker(org, user, "verify-4", **tok)

    async with tenant_session(str(org), str(user)) as s:
        lease = await leases_svc.acquire(
            s, org_id=org, actor_id=user, task_id=task_id, worker_id=holder_w
        )
        deadline = lease.expires_at

    async with tenant_session(str(org), str(user), **tok) as s:  # type: ignore[arg-type]
        with pytest.raises(ConflictError) as err:
            await leases_svc.acquire(
                s, org_id=org, actor_id=user, task_id=task_id, worker_id=other_w
            )
    # The worker's OWN label, not its uuid: a person reading a board
    # cannot resolve an id, and neither can an agent reading the prose.
    assert err.value.params["holder"] == "verify-3"
    assert err.value.params["expires_at"] == deadline.isoformat()

    # The same name the projection shows, so one holder reads as one
    # holder wherever it is met.
    async with tenant_session(str(org), str(user)) as s:
        live = await leases_svc.live_lease(s, task_id=task_id)
        assert live is not None
        assert await leases_svc.held_by(s, live) == "verify-3"

    # And the transition refusal carries it too, which is the path the
    # web UI takes.
    async with tenant_session(str(org), str(user), **tok) as s:
        task = await tasks_svc.get_task(s, org_id=org, task_id=task_id)
        with pytest.raises(ConflictError) as err2:
            await tasks_svc.set_state(
                s,
                org_id=org,
                actor_id=user,
                task_id=task_id,
                expected_version=task.version,
                state_id=states["working"],
                worker_id=other_w,
            )
    assert err2.value.params["holder"] == "verify-3"


async def test_a_person_can_free_a_held_task_without_taking_it(_embedder: None) -> None:
    """The lever the interface needed and the service did not have.

    Freeing is not the same as acquiring, and the difference is what
    somebody at a stuck board wants: the task AVAILABLE, not assigned to
    their browser tab -- which would have to hold a lease it will never
    release when the window closes, trading one stuck task for another.
    """
    org, user = await _org()
    states = await _states(org, user)
    (task_id,) = await _make_tasks(org, user, 1)
    stuck = await _worker(org, user, "stuck")
    next_up = await _worker(org, user, "next")

    async with tenant_session(str(org), str(user)) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task_id, worker_id=stuck)

    async with tenant_session(str(org), str(user)) as s:
        freed = await leases_svc.preempt(s, org_id=org, actor_id=user, task_id=task_id)
    assert freed is not None
    # Its own reason, so the sweep's count stays a measure of sessions
    # that died rather than of decisions somebody took.
    assert freed.release_reason == LeaseRelease.preempted.value

    # Free means free, and free for ANYBODY rather than for the person
    # who pressed it.
    async with tenant_session(str(org), str(user)) as s:
        taken, _ = await leases_svc.pull(
            s, org_id=org, actor_id=user, state_id=states["queued"], worker_id=next_up
        )
    assert taken.id == task_id

    # Nothing held: a second press says so instead of inventing a lease.
    async with tenant_session(str(org), str(user)) as s:
        await leases_svc.preempt(s, org_id=org, actor_id=user, task_id=task_id)
        assert await leases_svc.preempt(s, org_id=org, actor_id=user, task_id=task_id) is None


# --- through the MCP adapter -----------------------------------------------
#
# Everything above calls the service, where ``worker_id`` is already a
# ``UUID | None``. The tool that agents actually call takes it as an
# optional STRING, and the conversion between the two is a layer no test
# reached: the first defect below made every transition through MCP fail,
# and every test above passed while it did.


async def test_moving_a_task_through_mcp_without_a_worker_is_the_ordinary_call(
    _embedder: None,
) -> None:
    """The adapter, not the service, and that difference is the defect.

    ``set_task_state`` converted its optional ``worker_id`` string with
    an unguarded ``uuid.UUID(...)``, so omitting it -- which is what
    every caller that never took a lease does, and today that is all of
    them -- raised ``TypeError`` in the prologue, before any rule these
    tests cover ran. Reported from a session closing two cards on
    2026-09-16: three tasks in two projects, the same
    ``one of the hex, bytes, bytes_le, fields, or int arguments must be
    given``, and finished work left sitting in ``in_progress`` because no
    client could move it.

    The assertion is deliberately the whole reply rather than its absence
    of an error: a guard that swallowed the argument and moved nothing
    would satisfy the weaker one.
    """
    org, user = await _org()
    states = await _states(org, user)
    (task_id,) = await _make_tasks(org, user, 1)
    async with tenant_session(str(org), str(user)) as s:
        version = (await tasks_svc.get_task(s, org_id=org, task_id=task_id)).version

    principal = _PRINCIPAL.set((user, org, None))
    try:
        res = await execute_tool(
            name="set_task_state",
            arguments={
                "task_id": str(task_id),
                "expected_version": version,
                "state_id": str(states["working"]),
            },
        )
    finally:
        _PRINCIPAL.reset(principal)

    # The id comes back in the short form this surface speaks (ADR-0064): the
    # gateway shortens a task id on the way out and expands one on the way in,
    # including in an echo-back like this one, so that every id a caller reads
    # from Mycelium is spelled the same way whatever call produced it.
    assert res == {"task_id": str(task_id)[:8], "version": version + 1}
    async with tenant_session(str(org), str(user)) as s:
        assert (await tasks_svc.get_task(s, org_id=org, task_id=task_id)).state_id == (
            states["working"]
        )


async def test_reading_who_holds_what_through_mcp_without_naming_a_worker(
    _embedder: None,
) -> None:
    """The same conversion, in the tool that exists to prevent conflicts.

    ``task_leases_list`` is how a session sees its collaborators instead
    of discovering them at a refused write, and ``worker_id`` NARROWS it
    to one holder. The unfiltered call is the one ADR-0063 describes, and
    it raised the same ``TypeError``: the only tool that answers "who
    holds this" could not be called without already knowing the answer.
    """
    org, user = await _org()
    await _states(org, user)
    (task_id,) = await _make_tasks(org, user, 1)
    holder = await _worker(org, user, "holder-1")
    async with tenant_session(str(org), str(user)) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task_id, worker_id=holder)

    principal = _PRINCIPAL.set((user, org, None))
    try:
        rows = await execute_tool(name="task_leases_list", arguments={})
    finally:
        _PRINCIPAL.reset(principal)

    # The paginated envelope every list here speaks, not a bare list: the
    # live half fits one page, the released history is what grows.
    assert rows["truncated"] is False and rows["next_cursor"] is None
    items = rows["items"]
    assert [r["task_id"] for r in items] == [str(task_id)[:8]]  # short form, see above
    assert items[0]["worker_id"] == str(holder)
    # The NAME travels with it, because neither a person nor an agent can
    # resolve a uuid, and a refusal that names nobody sends both round a
    # loop that cannot terminate.
    assert items[0]["holder"] == "holder-1"


# --- paging the history, and telling my sessions from everybody's --------


async def test_the_history_pages_without_repeating_or_skipping_a_row(_embedder: None) -> None:
    """The released list is the only unbounded one here.

    Live possessions are bounded by the sessions running, so a limit
    covers them and a truncation would be a curiosity. The history keeps
    a row per acquisition for as long as the retention does, and a limit
    alone drops the OLDEST rows in silence -- which on this list are the
    handoffs somebody is looking for. Paged by the order's own key, so
    the pages partition the rows exactly.
    """
    org, user = await _org()
    states = await _states(org, user)
    tasks_ids = await _make_tasks(org, user, 5)
    worker = await _worker(org, user, "pager")
    for task_id in tasks_ids:
        async with tenant_session(str(org), str(user)) as s:
            await leases_svc.acquire(
                s, org_id=org, actor_id=user, task_id=task_id, worker_id=worker
            )
            await leases_svc.release(
                s,
                org_id=org,
                actor_id=user,
                task_id=task_id,
                reason=LeaseRelease.explicit,
                worker_id=worker,
            )
    assert states  # the workflow exists; this test does not move anything

    seen: list[uuid.UUID] = []
    after: tuple[dt.datetime, uuid.UUID] | None = None
    for _ in range(10):  # a bound, so a broken cursor fails instead of hanging
        async with tenant_session(str(org), str(user)) as s:
            page = await leases_svc.list_leases(
                s, org_id=org, include_released=True, after=after, limit=2
            )
        if not page:
            break
        seen += [x.id for x in page]
        after = (page[-1].acquired_at, page[-1].id)

    assert len(seen) == 5, seen
    assert len(set(seen)) == 5, "a page repeated a row"
    async with tenant_session(str(org), str(user)) as s:
        whole = await leases_svc.list_leases(s, org_id=org, include_released=True, limit=50)
    assert seen == [x.id for x in whole], "the pages are not the unpaged order"


async def test_a_person_can_ask_which_sessions_are_theirs(_embedder: None) -> None:
    """``mine_only`` where there is no credential to key on.

    Over MCP the narrowing is by token, because every agent session
    authenticates as the same user and the credential is the finer key.
    In a browser there is no token at all, so that narrowing would return
    nothing; the row records who opened it, and for a person that is the
    answer. Two members of one workspace is the case that tells the two
    apart from "everything in the org".
    """
    org, owner = await _org()
    member_email = f"{uuid.uuid4().hex[:10]}@example.test"
    async with admin_session() as s:
        await signup(s, email=member_email, password="pw-strong-123", org_name="throwaway")
    async with tenant_session(str(org), str(owner)) as s:
        member_id = await add_member(
            s, org_id=org, actor_id=owner, email=member_email, role="member"
        )
    async with tenant_session(str(org), str(owner)) as s:
        mine = await workers_svc.open_worker(s, org_id=org, actor_id=owner, label="mine")
    async with tenant_session(str(org), str(member_id)) as s:
        theirs = await workers_svc.open_worker(s, org_id=org, actor_id=member_id, label="theirs")

    async with tenant_session(str(org), str(owner)) as s:
        everybody = await workers_svc.list_workers(s, org_id=org)
        only_mine = await workers_svc.list_workers(s, org_id=org, user_id=owner)
    assert {w.id for w in everybody} >= {mine.id, theirs.id}
    assert {w.id for w in only_mine} == {mine.id}


async def test_a_session_is_told_to_take_work_before_it_can_collide(_embedder: None) -> None:
    """The mechanism is voluntary, so it has to be said where a session
    reads.

    Possession constrains only what it covers -- that is what keeps the
    UI, the CLI and the scheduler working -- so a session that never
    takes a task moves it anyway and shows nobody. Measured on
    2026-09-18, two of the twenty-five tasks in a working state had a
    holder, and the reason was not refusal: the instructions and
    ``whoami``, which is what a session reads at turn 1, did not mention
    the verbs at all. A mechanism that has to be asked for is a
    mechanism nobody uses.

    Pinned on the two verbs and on both places, because dropping either
    puts it back to being advice somebody has to go and find.
    """
    from mycelium_mcp.server import _INSTRUCTIONS_BODY

    for verb in ("worker_open", "task_pull"):
        assert verb in _INSTRUCTIONS_BODY, f"the bootstrap instructions must name {verb!r}"

    org, user = await _org()
    principal = _PRINCIPAL.set((user, org, None))
    try:
        me = await execute_tool(name="whoami", arguments={})
    finally:
        _PRINCIPAL.reset(principal)
    pointers = " ".join(me["pointers"].values())
    for verb in ("worker_open", "task_pull"):
        assert verb in pointers, f"whoami must point at {verb!r}"


# --- possession is required of a credential, not of a person ------------


async def test_an_agent_credential_must_take_a_task_before_it_moves_it(
    _embedder: None,
) -> None:
    """The half that saying it could not buy.

    Possession was voluntary, so a session that never took a task moved
    it anyway and appeared nowhere: two holders across twenty-five tasks
    in a working state, and the other twenty-three were sessions nobody
    had told rather than sessions the server refused. Telling them is
    cheap and does not close it, because the failure it prevents is
    SILENT -- two sessions doing the same work, each reading the task as
    free, neither ever finding out.

    The refusal carries the repair, because whoever meets it has by
    definition never used the mechanism.
    """
    org, user = await _org()
    states = await _states(org, user)
    (task_id,) = await _make_tasks(org, user, 1)
    async with tenant_session(str(org), str(user)) as s:
        version = (await tasks_svc.get_task(s, org_id=org, task_id=task_id)).version

    async with tenant_session(
        str(org), str(user), actor_kind="mcp_token", actor_subject_id=str(uuid.uuid4())
    ) as s:
        with pytest.raises(ConflictError) as err:
            await tasks_svc.set_state(
                s,
                org_id=org,
                actor_id=user,
                task_id=task_id,
                expected_version=version,
                state_id=states["working"],
            )
    assert err.value.code is MessageCode.LEASE_REQUIRED
    detail = str(err.value)
    for verb in ("worker_open", "task_pull", "task_lease_acquire"):
        assert verb in detail, f"the refusal must name {verb!r}: it is the whole repair"

    # And nothing moved: a refused write is refused, not half applied.
    async with tenant_session(str(org), str(user)) as s:
        assert (await tasks_svc.get_task(s, org_id=org, task_id=task_id)).state_id != (
            states["working"]
        )


async def test_the_same_agent_moves_it_once_it_has_taken_it(_embedder: None) -> None:
    """The refusal is a door with a handle, not a wall: the sequence the
    message names works, and it is the one ``task_pull`` performs in a
    single call."""
    org, user = await _org()
    states = await _states(org, user)
    (task_id,) = await _make_tasks(org, user, 1)
    token = str(uuid.uuid4())
    holder = await _worker(org, user, "taker", actor_kind="mcp_token", actor_subject_id=token)

    async with tenant_session(
        str(org), str(user), actor_kind="mcp_token", actor_subject_id=token
    ) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task_id, worker_id=holder)
        version = (await tasks_svc.get_task(s, org_id=org, task_id=task_id)).version
        await tasks_svc.set_state(
            s,
            org_id=org,
            actor_id=user,
            task_id=task_id,
            expected_version=version,
            state_id=states["working"],
            worker_id=holder,
        )

    async with tenant_session(str(org), str(user)) as s:
        assert (await tasks_svc.get_task(s, org_id=org, task_id=task_id)).state_id == (
            states["working"]
        )


async def test_a_person_still_moves_a_task_nobody_took(_embedder: None) -> None:
    """What the enforcement must NOT reach.

    ADR-0063 kept every path that predates possession working, and this
    is that promise: the board, the CLI, the scheduler and a dispatched
    agent run move tasks they never took. The discriminator is the one
    this module already trusts for the owner exemption -- a credential,
    not a person -- so the rule lands on the population that collides and
    on nobody else.
    """
    org, user = await _org()
    states = await _states(org, user)
    (task_id,) = await _make_tasks(org, user, 1)

    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.get_task(s, org_id=org, task_id=task_id)
        await tasks_svc.set_state(
            s,
            org_id=org,
            actor_id=user,
            task_id=task_id,
            expected_version=task.version,
            state_id=states["working"],
        )
    async with tenant_session(str(org), str(user)) as s:
        assert (await tasks_svc.get_task(s, org_id=org, task_id=task_id)).state_id == (
            states["working"]
        )


async def test_the_rule_can_be_turned_off_without_a_release(_embedder: None) -> None:
    """It can stop every agent session at once, so the way back is a
    setting and not a deploy. Asserted rather than assumed: a switch
    nobody has seen move is a switch that does not work."""
    org, user = await _org()
    states = await _states(org, user)
    (task_id,) = await _make_tasks(org, user, 1)
    async with tenant_session(str(org), str(user)) as s:
        version = (await tasks_svc.get_task(s, org_id=org, task_id=task_id)).version

    settings = get_settings()
    settings.task_lease_required_for_agents = False
    try:
        async with tenant_session(
            str(org), str(user), actor_kind="mcp_token", actor_subject_id=str(uuid.uuid4())
        ) as s:
            await tasks_svc.set_state(
                s,
                org_id=org,
                actor_id=user,
                task_id=task_id,
                expected_version=version,
                state_id=states["working"],
            )
    finally:
        settings.task_lease_required_for_agents = True

    async with tenant_session(str(org), str(user)) as s:
        assert (await tasks_svc.get_task(s, org_id=org, task_id=task_id)).state_id == (
            states["working"]
        )
