"""Eleventh adversarial verification of tasks b871a510, f17b0650 and 17559804.

Written by a verifier that is not an author of the change and ran none of the
ten earlier verifications. Each test states what the task, its ADR or the
tenth correction claims, and fails when the delivery does not hold it. A
test that passes is an attack that found nothing.

The boundary (docs/adr/0102, docs/adr/0104, fixed after the tenth
verification): a model acts only through the server's surfaces; whoever runs
SQL as the application's role may arm any setting. So an SQL attack counts
only against what is claimed to hold "against every session": the
privileges and the invariants that read no setting, and the ADR's own words.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _close,
    _decide,
    _embedder,
    _org,
)
from tests_helpers import contract_passed, handoff_if_owed, refusal_params

from mycelium_core.errors import ConflictError, DomainError
from mycelium_core.models.task import Task
from mycelium_core.services import tasks as tasks_svc

__all__ = ["_embedder"]

WHO = pytest.mark.parametrize("who", [PERSON, AGENT], ids=["person", "model"])


# ----- 1. no write the application can make takes an author away -------------


@WHO
async def test_moving_the_round_by_sql_does_not_take_an_author_away(
    _embedder: None, who: dict[str, str]
) -> None:
    """ADR-0102 ("The author predicate reads nothing else, and is monotone in
    those rows, so no write takes an author away"; "The tenth verification's
    erasures are refused with permission denied from a model's settings and
    from a person's") and ``authorship.round_author`` ("no write the
    application can make takes an author away").

    The predicate reads ``task_moves`` for ``Task.work_round``, and the
    application's role is granted UPDATE of ``tasks.work_round``; the only
    trigger that judges it (``tasks_waiting_guard``) asks ``caller_is_model``
    and only for a round already waiting for a person. One UPDATE moves the
    task to a round with no rows, and the author closes its own work: the
    tenth verification's erasure, with one column instead of three writes."""
    o = await _org()
    task_id = await o.task()
    author = await o.worker("author")
    await o.work_and_hand_off(task_id, author)
    # Refused for every session since the eleventh correction
    # (``tasks_round_only_on_reopen``): the round does not move, and the
    # author is still refused below. Either outcome of the write is held to
    # the same close.
    try:
        async with o.session(who) as s:  # type: ignore[attr-defined]
            await s.execute(
                text("UPDATE tasks SET work_round = work_round + 1 WHERE id = :t"), {"t": task_id}
            )
    except DBAPIError as refused:
        assert "insufficient" in type(refused.orig).__name__.lower() or (
            getattr(refused.orig, "sqlstate", None) == "42501"
        ), refused
    await o.take(AGENT, task_id, author)
    with pytest.raises(ConflictError):
        await o.move(AGENT, task_id, "closed", author)


# ----- 5. a decision raced by a reopen that has not committed yet -------------


async def test_a_decision_written_under_an_uncommitted_reopen_does_not_close_the_new_round(
    _embedder: None,
) -> None:
    """b871a510 (ninth and tenth corrections): a decision is about the round
    the person saw. Here the reopen holds the task's row, uncommitted, while
    the person decides: the service and the trigger both read the old round,
    and the reopen commits after the decision. The decision must not close
    the rework of the new round."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await o.move(PERSON, task_id, "closed")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        round_seen = (
            await s.execute(select(Task.work_round).where(Task.id == task_id))
        ).scalar_one()

    reopened, go_on = asyncio.Event(), asyncio.Event()

    async def reopen() -> None:
        version = await o.version(task_id)
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await tasks_svc.set_state(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task_id,
                expected_version=version,
                state_id=o.states["working"],
                report=await contract_passed(s, task_id, o.states["working"], None),
            )
            reopened.set()
            await go_on.wait()

    job = asyncio.create_task(reopen())
    await asyncio.wait_for(reopened.wait(), 10)
    decided = await asyncio.wait_for(_decide(o, PERSON, [task_id]), 10)
    go_on.set()
    await job
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        assert (
            await s.execute(select(Task.work_round).where(Task.id == task_id))
        ).scalar_one() == round_seen + 1
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.take(AGENT, task_id, author)
    await o.move(AGENT, task_id, "checking", author)
    await o.take(AGENT, task_id, checker)
    with pytest.raises(DomainError) as exc:
        await _close(o, task_id, "wontfix", checker, decision_id=decided)
    assert refusal_params(exc.value.params) == {"reason": "decision_of_another_round"}


# ----- 3. the spend a budget is read from only grows --------------------------


async def test_editing_the_workflow_does_not_take_spend_away_from_a_task(
    _embedder: None,
) -> None:
    """f17b0650, ADR-0104: "``task_leases``, from which the budget is summed,
    is never deleted by the application [...] So the spend a task's budget is
    read from only grows." ``task_leases.state_id`` references
    ``workflow_states`` ON DELETE CASCADE, and ``workflow.update_workflow``
    deletes a state no task is in now (REST ``PUT /workflows/{id}``, MCP,
    CLI, web): the possessions taken in it go with it, and so does what
    they cost. The person edited a workflow, and decided nothing about the
    budget of the tasks that once passed through the state."""
    from mycelium_core.models.workflow import CloseEvidence
    from mycelium_core.services import escalations as escalations_svc
    from mycelium_core.services import workflow as wf_svc
    from mycelium_core.services.verifications import PossessionCost

    o = await _org()
    task_id = await o.task()
    w = await o.worker("author")
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, w)
    version = await o.version(task_id)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await handoff_if_owed(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            into_state_id=o.states["checking"],
            worker_id=w,
        )
        await tasks_svc.set_state(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            expected_version=version,
            state_id=o.states["checking"],
            worker_id=w,
            cost=PossessionCost(tokens=5000),
            report=await contract_passed(s, task_id, o.states["checking"], None),
        )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        before = await escalations_svc.spent(s, task_id=task_id)
    assert before.tokens == 5000

    # The person retires the state "working": no task is in it now.
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        wf_id = (
            await s.execute(
                text("SELECT workflow_id FROM workflow_states WHERE id = :s"),
                {"s": o.states["checking"]},
            )
        ).scalar_one()
        states = await wf_svc.get_states(s, wf_id)
        edits = [
            wf_svc.StateEdit(
                id=st.id,
                name=st.name,
                ord=st.ord,
                is_initial=st.is_initial,
                is_terminal=st.is_terminal,
                closes_work=st.closes_work,
                checks_work=st.checks_work,
                close_evidence=CloseEvidence(st.close_evidence),
            )
            for st in states
            if st.name != "working"
        ]
        await wf_svc.update_workflow(
            s,
            org_id=o.org,
            actor_id=o.user,
            workflow_id=wf_id,
            name="retired-working",
            states=edits,
            transitions=[
                ("queued", "checking"),
                ("checking", "closed"),
                ("queued", "dropped"),
            ],
        )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        after = await escalations_svc.spent(s, task_id=task_id)
    assert after.tokens >= before.tokens, (before, after)
