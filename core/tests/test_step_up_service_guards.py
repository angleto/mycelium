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
