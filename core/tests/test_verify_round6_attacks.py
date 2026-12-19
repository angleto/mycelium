"""Sixth adversarial verification of tasks b871a510, f17b0650 and 17559804.

Written by a verifier that is not an author of the change and did not run the
five earlier verifications. Each test states what the task, or the fifth
correction, requires, and fails when the delivery does not hold it. A test
that passes is an attack that found nothing.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select, update
from test_task_close_check import (  # type: ignore[import-not-found]
    PERSON,
    SENT_BACK,
    _assistant_session,
    _embedder,
    _Org,
    _org,
)
from tests_helpers import a_run_nothing_started, handoff_if_owed

from mycelium_core.db import with_actor
from mycelium_core.errors import ConflictError, DomainError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_run import AgentRun, AgentRunStatus
from mycelium_core.models.task import Task
from mycelium_core.models.verification import Verification
from mycelium_core.services import escalations as escalations_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc

__all__ = ["_embedder"]


async def _run_moves_into_station(o: _Org, task_id: uuid.UUID, assignee: uuid.UUID | None) -> None:
    """A dispatched run of ``task_id`` moves it from ``working`` into the
    checking station, as ``agent_runtime._run_tool('set_task_state')`` does
    inside ``with_actor('agent_run', run.id)``. ``assignee`` is the identity
    the task is assigned to when the run moves it."""
    await o.move(PERSON, task_id, "working")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(update(Task).where(Task.id == task_id).values(assignee_id=assignee))
        run = AgentRun(
            org_id=o.org,
            task_id=task_id,
            status=AgentRunStatus.running,
            steps=0,
            credits_spent=Decimal(0),
        )
        s.add(run)
        await s.flush()
        run_id = run.id
    version = await o.version(task_id)
    # The run row names no principal: nothing started it, so nothing minted
    # it a worker either (``tests_helpers.a_run_nothing_started``).
    with a_run_nothing_started():
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            async with with_actor(s, actor_kind="agent_run", actor_subject_id=str(run_id)):
                await handoff_if_owed(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    task_id=task_id,
                    into_state_id=o.states["checking"],
                )
                await tasks_svc.set_state(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    task_id=task_id,
                    expected_version=version,
                    state_id=o.states["checking"],
                )


# ----- point 4: the fail-closed author, who unblocks it and what they see ----


async def test_a_checker_that_never_touched_the_task_is_not_told_it_authored_it(
    _embedder: None,
) -> None:
    """A run of an ``llm_agent`` task bound to no assistant yet (ADR-0028,
    the scheduler's ordinary dispatch of such a task) acts for a principal
    ``mover_principal`` cannot name, and its move makes every worker an
    author. A checker that never saw the task is refused with
    ``task.lease.self_verification``, whose message says the worker "held the
    task outside a checking station ... or handed it into the station":
    false for this worker, and silent on the only way through (a person
    closes). The refusal should name the real cause."""
    o = await _org()
    task_id = await o.task()
    await _run_moves_into_station(o, task_id, None)
    checker_session, _ = await _assistant_session(o, "stranger")
    checker = await o.worker("stranger", checker_session)
    await o.take(checker_session, task_id, checker)
    version = await o.version(task_id)
    with pytest.raises(ConflictError) as exc:
        async with o.session(checker_session) as s:  # type: ignore[attr-defined]
            await tasks_svc.set_state(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task_id,
                expected_version=version,
                state_id=o.states["closed"],
                worker_id=checker,
            )
    assert exc.value.code != MessageCode.LEASE_SELF_VERIFICATION, (
        "a worker that never held, moved or handed in the task is told it authored it"
    )


async def test_a_task_no_model_may_close_does_not_vanish_from_every_queue_unseen(
    _embedder: None,
) -> None:
    """Fail-closed must not mean lost. After a run with no nameable principal
    moved the task into the station, ``round_author`` is true for every
    worker, so ``pull`` on the station (``_not_my_round``, on by default)
    hands it to nobody, and nothing tells the person that only they can
    close it: no escalation is opened (task f17b0650: a task returns to the
    person as a decision when an agent cannot go on). Either a checker gets
    it, or the person is told."""
    o = await _org()
    task_id = await o.task()
    await _run_moves_into_station(o, task_id, None)
    checker_session, _ = await _assistant_session(o, "stranger")
    checker = await o.worker("stranger", checker_session)
    pulled = True
    try:
        async with o.session(checker_session) as s:  # type: ignore[attr-defined]
            await leases_svc.pull(
                s,
                org_id=o.org,
                actor_id=o.user,
                state_id=o.states["checking"],
                worker_id=checker,
            )
    except NotFoundError as exc:
        assert exc.code == MessageCode.LEASE_QUEUE_EMPTY
        pulled = False
    # Adapted in the eighth correction: the person is told by the list of
    # tasks waiting for them, derived from the moves, not by a row.
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        waiting = task_id in {
            t.id
            for t, _, _ in await escalations_svc.waiting_for_a_person(
                s, org_id=o.org, actor_id=o.user
            )
        }
    assert pulled or waiting, (
        "the task sits in the station, handed to no checker, and the person is not told"
    )


async def test_a_checker_is_not_recorded_as_an_author_of_the_work_it_checked(
    _embedder: None,
) -> None:
    """Task 17559804: each verification records the authors of the round, and
    the escape rate is computed per configuration of verification from them.
    With an unnamed principal in the round, ``verifications.round_authors``
    lists every worker of the workspace, the checker included: the record
    says the checker checked its own work. A checker that never touched the
    task sends it back (a move that is not a close, so it is admitted)."""
    o = await _org()
    task_id = await o.task()
    await _run_moves_into_station(o, task_id, None)
    checker_session, _ = await _assistant_session(o, "stranger")
    checker = await o.worker("stranger", checker_session)
    bystander = await o.worker("bystander")
    await o.take(checker_session, task_id, checker)
    await o.move(checker_session, task_id, "working", checker, SENT_BACK)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        row = (
            await s.execute(select(Verification).where(Verification.task_id == task_id))
        ).scalar_one()
    assert checker not in row.author_worker_ids, row.author_worker_ids
    assert bystander not in row.author_worker_ids, row.author_worker_ids


# ----- point 2: the run's principal and a reassignment ----------------------


async def test_a_run_s_assistant_stays_the_author_after_the_task_is_reassigned(
    _embedder: None,
) -> None:
    """The run of assistant ``bot`` moves the task into the station; a person
    then reassigns the task to another assistant; ``bot`` takes it with a
    worker and closes it. The principal is read at the move, so ``bot`` is
    still an author."""
    o = await _org()
    task_id = await o.task()
    bot_session, bot_id = await _assistant_session(o, "bot")
    _, other_id = await _assistant_session(o, "other")
    from mycelium_core.models.identity import Identity

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        ids = {
            aid: iid
            for iid, aid in (
                await s.execute(
                    select(Identity.id, Identity.ai_assistant_id).where(
                        Identity.ai_assistant_id.in_([bot_id, other_id])
                    )
                )
            ).all()
        }
    await _run_moves_into_station(o, task_id, ids[bot_id])
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(update(Task).where(Task.id == task_id).values(assignee_id=ids[other_id]))
    own = await o.worker("own", bot_session)
    await o.take(bot_session, task_id, own)
    version = await o.version(task_id)
    with pytest.raises((ConflictError, DomainError)):
        async with o.session(bot_session) as s:  # type: ignore[attr-defined]
            await tasks_svc.set_state(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task_id,
                expected_version=version,
                state_id=o.states["closed"],
                worker_id=own,
            )
