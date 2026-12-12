"""Each act a service reserves to a person is refused to a person's session
that no passkey approved, at the service, and done once approved
(docs/adr/0112).

Over REST the route gate holds most of these before the service runs, so
a REST test does not show that the service's own guard holds: these call
the service directly, as the MCP surface and every in-process caller do,
with nothing in front of the guard. Each test is the one
``api/tests/test_step_up.py::SERVICE_GUARDS`` names for its guard, and
removing the guard turns it red (the mutants of task 6568cd4d, round 5).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

import pytest
from tests_helpers import approved_act

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.person_decision import DecisionKind
from mycelium_core.services import escalations, person_decisions, tasks
from mycelium_core.services import workflow as wf
from mycelium_core.services.auth import signup
from mycelium_core.services.step_up import StepUpRequired

pytestmark = pytest.mark.step_up_live


async def _person() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        a = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="GUARDS",
        )
    return a.org_id, a.user_id


async def _held_then_done(
    org: uuid.UUID, user: uuid.UUID, act: Callable[[Any], Awaitable[Any]]
) -> Any:
    """``act`` in the person's session: refused without an approval, with
    nothing written, then done with one."""
    with pytest.raises(StepUpRequired):
        async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
            await act(s)
    with approved_act():
        async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
            return await act(s)


async def _task(org: uuid.UUID, user: uuid.UUID) -> uuid.UUID:
    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        return (await tasks.create_task(s, org_id=org, actor_id=user, title="guarded")).id


async def test_decide_and_revoke_at_the_service() -> None:
    org, user = await _person()
    tid = await _task(org, user)
    decision = await _held_then_done(
        org,
        user,
        lambda s: person_decisions.decide(
            s,
            org_id=org,
            actor_id=user,
            kind=DecisionKind.wontfix,
            task_ids=[tid],
            reason="not worth it",
        ),
    )
    await _held_then_done(
        org,
        user,
        lambda s: person_decisions.revoke(
            s, org_id=org, actor_id=user, decision_id=decision.row.id
        ),
    )


async def test_budget_and_threshold_at_the_service() -> None:
    org, user = await _person()
    tid = await _task(org, user)
    task = await _held_then_done(
        org,
        user,
        lambda s: escalations.set_budget(
            s,
            org_id=org,
            actor_id=user,
            task_id=tid,
            tokens=500,
            credits=Decimal("1"),
            seconds=None,
        ),
    )
    assert task.budget_tokens == 500
    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        workflow_id = (await wf.get_default_workflow(s, org)).id
    assert (
        await _held_then_done(
            org,
            user,
            lambda s: escalations.set_threshold(
                s, org_id=org, actor_id=user, workflow_id=workflow_id, failures=4
            ),
        )
        == 4
    )


async def test_workflow_edit_at_the_service() -> None:
    org, user = await _person()
    made = await _held_then_done(
        org,
        user,
        lambda s: wf.create_workflow(
            s,
            org_id=org,
            actor_id=user,
            name=f"guarded-{uuid.uuid4().hex[:6]}",
            states=[
                wf.StateSpec(name="open", ord=0, is_initial=True),
                wf.StateSpec(name="closed", ord=1, is_terminal=True),
            ],
            transitions=[("open", "closed")],
        ),
    )
    assert made.id is not None


async def _to_the_edge_of_closing(org: uuid.UUID, user: uuid.UUID, tid: uuid.UUID) -> uuid.UUID:
    """Walk the task, as the person, to a state one step from one that
    closes the work, by the workflow's own transitions (no state is named),
    and return that closing state. The steps before it close nothing and
    need no approval."""
    from sqlalchemy import select

    from mycelium_core.models.task import Task
    from mycelium_core.models.workflow import WorkflowState, WorkflowTransition

    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        task = (await s.execute(select(Task).where(Task.id == tid))).scalar_one()
        start = task.state_id
        wf_id = (
            await s.execute(select(WorkflowState.workflow_id).where(WorkflowState.id == start))
        ).scalar_one()
        closing = set(
            (
                await s.execute(
                    select(WorkflowState.id).where(
                        WorkflowState.workflow_id == wf_id, WorkflowState.closes_work
                    )
                )
            ).scalars()
        )
        edges = (
            await s.execute(
                select(WorkflowTransition.from_state_id, WorkflowTransition.to_state_id).where(
                    WorkflowTransition.workflow_id == wf_id
                )
            )
        ).all()
    path: dict[uuid.UUID, list[uuid.UUID]] = {start: []}
    queue = [start]
    found: tuple[list[uuid.UUID], uuid.UUID] | None = None
    while queue and found is None:
        at = queue.pop(0)
        for a, b in edges:
            if a != at:
                continue
            if b in closing:
                found = (path[at], b)
                break
            if b not in path:
                path[b] = [*path[at], b]
                queue.append(b)
    assert found is not None, "the default workflow has no path to a closing state"
    steps, close_into = found
    for step in steps:
        async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
            version = (await s.execute(select(Task.version).where(Task.id == tid))).scalar_one()
            await tasks.set_state(
                s, org_id=org, actor_id=user, task_id=tid, expected_version=version, state_id=step
            )
    return close_into


async def _version(org: uuid.UUID, user: uuid.UUID, tid: uuid.UUID) -> int:
    from sqlalchemy import select

    from mycelium_core.models.task import Task

    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        return (await s.execute(select(Task.version).where(Task.id == tid))).scalar_one()


async def test_a_close_no_agent_checked_at_the_service() -> None:
    """F1 of the fourth verification of task 6568cd4d: a person's close of
    work that names no person as its verifier skips the agent's check, and
    is the person's decision; their session alone does not make it."""
    org, user = await _person()
    tid = await _task(org, user)
    close_into = await _to_the_edge_of_closing(org, user, tid)
    version = await _version(org, user, tid)
    await _held_then_done(
        org,
        user,
        lambda s: tasks.set_state(
            s,
            org_id=org,
            actor_id=user,
            task_id=tid,
            expected_version=version,
            state_id=close_into,
        ),
    )


async def test_a_person_who_checks_the_work_closes_it_with_their_session() -> None:
    """The other side of the same guard: a person who named themselves the
    task's verifier asked to do the check, and closes with their session,
    as before."""
    from mycelium_core.services import identities

    org, user = await _person()
    tid = await _task(org, user)
    close_into = await _to_the_edge_of_closing(org, user, tid)
    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        me = (await identities.ensure_for_user(s, org_id=org, user_id=user)).id
    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        await tasks.set_verifier(
            s,
            org_id=org,
            actor_id=user,
            task_id=tid,
            expected_version=await _version(org, user, tid),
            verifier_id=me,
        )
    version = await _version(org, user, tid)
    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        await tasks.set_state(
            s, org_id=org, actor_id=user, task_id=tid, expected_version=version, state_id=close_into
        )


async def test_an_act_on_a_waiting_task_at_the_service() -> None:
    """F2 of the fourth verification of task 6568cd4d, as Angelo decided it
    (comment 923ecd49): while an escalation waits, the acts the wait refuses
    to a model are the person's decision, and their session alone does not
    do them. Archiving stands for the set: each door of the set asks the
    same guard (``escalations.assert_not_waiting``). Editing the title is
    not in the set, and is done with the session alone."""
    from mycelium_core.models.escalation import EscalationReason

    org, user = await _person()
    tid = await _task(org, user)
    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        await escalations.escalate(
            s,
            org_id=org,
            actor_id=user,
            task_id=tid,
            reason=EscalationReason.scope,
            proposal="split it",
        )
    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        await tasks.update_task(
            s,
            org_id=org,
            actor_id=user,
            task_id=tid,
            expected_version=await _version(org, user, tid),
            values={"title": "renamed with the session"},
        )
    version = await _version(org, user, tid)
    await _held_then_done(
        org,
        user,
        lambda s: tasks.archive_task(
            s, org_id=org, actor_id=user, task_id=tid, expected_version=version, archived=True
        ),
    )
