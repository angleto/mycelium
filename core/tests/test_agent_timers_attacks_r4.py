"""Fourth verification of task 6568cd4d: attacks on the timer handed to
agents (docs/adr/0083 as amended on 2026-12-12), against Postgres.

Each test states the claim it attacks.
"""

from __future__ import annotations

import uuid

import pytest
from test_agent_timers import _start, _world  # type: ignore[import-not-found]

from mycelium_core.errors import DomainError, NotFoundError
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import time_tracking as tt


async def test_an_agent_does_not_resume_a_timer_on_a_deleted_task() -> None:
    """Claim: resuming is starting the next entry "as starting a timer
    does". Starting refuses a deleted task (``tasks.get_task``). Attack: an
    agent times a task and pauses; the person deletes the task; the agent
    resumes. A new running, billable entry on a deleted task must not open."""
    w = await _world()
    task = await w.task("to delete")
    token = str(uuid.uuid4())
    worker = await w.worker(token)
    await _start(w, token, task, worker_id=worker)
    async with w.agent(token) as s:
        await tt.pause_timer(s, org_id=w.org, actor_id=w.user, worker_id=worker)
    async with w.person() as s:
        t = await tasks_svc.get_task(s, org_id=w.org, task_id=task)
        await tasks_svc.soft_delete_task(
            s, org_id=w.org, actor_id=w.user, task_id=task, expected_version=t.version
        )
    # Starting on it is refused.
    with pytest.raises((DomainError, NotFoundError)):
        await _start(w, token, task, worker_id=worker)
    # Resuming on it must be refused the same way.
    resumed = None
    try:
        async with w.agent(token) as s:
            resumed = await tt.resume_timer(s, org_id=w.org, actor_id=w.user, worker_id=worker)
    except (DomainError, NotFoundError):
        return
    raise AssertionError(
        f"an agent resumed a timer on a deleted task: entry {resumed.id} "
        f"running={resumed.ended_at is None}"
    )


async def test_an_agent_does_not_pause_or_resume_another_credentials_worker() -> None:
    """Claim: an agent works its own worker's timer only. Attack: a second
    credential names the first one's worker to pause and to resume it."""
    w = await _world()
    task = await w.task("t")
    token, other = str(uuid.uuid4()), str(uuid.uuid4())
    worker = await w.worker(token)
    running = await _start(w, token, task, worker_id=worker)
    with pytest.raises(NotFoundError):
        async with w.agent(other) as s:
            await tt.pause_timer(s, org_id=w.org, actor_id=w.user, worker_id=worker)
    assert (await w.entry(running.id)).ended_at is None
    async with w.agent(token) as s:
        await tt.pause_timer(s, org_id=w.org, actor_id=w.user, worker_id=worker)
    with pytest.raises(NotFoundError):
        async with w.agent(other) as s:
            await tt.resume_timer(s, org_id=w.org, actor_id=w.user, worker_id=worker)
