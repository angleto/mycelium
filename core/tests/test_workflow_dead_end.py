"""A workflow in which some state cannot reach a terminal one is refused.

Readiness guarantees that some open task can always start
(theory/Ready.sym, ``NO_DEADLOCK``); that is progress towards completion
only if every state of the workflow leads, through its transitions, to a
terminal state. Before this check ``create_workflow`` and
``update_workflow`` asked only for exactly one initial state, so a state
with no way out, or a workflow with no terminal state at all, was accepted
and a task in it could never be finished.

Observed against the code before the check: the three refusal tests fail,
the workflow being created or updated.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.auth import signup

PERSON = {"actor_kind": "human_api"}


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _workspace() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="DEADEND",
        )
    return r.org_id, r.user_id


STATES = [
    wf_svc.StateSpec(name="todo", ord=0, is_initial=True),
    wf_svc.StateSpec(name="doing", ord=1),
    wf_svc.StateSpec(name="parked", ord=2),
    wf_svc.StateSpec(name="done", ord=3, is_terminal=True),
]


async def _create(
    org: uuid.UUID,
    user: uuid.UUID,
    states: list[wf_svc.StateSpec],
    transitions: list[tuple[str, str]],
) -> uuid.UUID:
    async with tenant_session(str(org), str(user), **PERSON) as s:  # type: ignore[arg-type]
        w = await wf_svc.create_workflow(
            s,
            org_id=org,
            actor_id=user,
            name=f"w-{uuid.uuid4().hex[:8]}",
            states=states,
            transitions=transitions,
        )
        return w.id


async def test_a_state_with_no_way_to_a_terminal_one_is_refused() -> None:
    org, user = await _workspace()
    with pytest.raises(DomainError) as exc:
        # ``parked`` is reachable and has no way out.
        await _create(
            org, user, STATES, [("todo", "doing"), ("doing", "parked"), ("doing", "done")]
        )
    assert exc.value.code == MessageCode.WORKFLOW_DEAD_END
    assert exc.value.params == {"states": "parked"}


async def test_a_workflow_with_no_terminal_state_is_refused() -> None:
    org, user = await _workspace()
    with pytest.raises(DomainError) as exc:
        await _create(
            org,
            user,
            [wf_svc.StateSpec(name="a", is_initial=True), wf_svc.StateSpec(name="b", ord=1)],
            [("a", "b"), ("b", "a")],
        )
    assert exc.value.code == MessageCode.WORKFLOW_DEAD_END
    assert exc.value.params == {"states": "a, b"}


async def test_every_state_finishing_is_accepted_and_an_edit_cannot_strand_one() -> None:
    org, user = await _workspace()
    wid = await _create(
        org,
        user,
        STATES,
        [("todo", "doing"), ("doing", "parked"), ("parked", "doing"), ("doing", "done")],
    )
    async with tenant_session(str(org), str(user), **PERSON) as s:  # type: ignore[arg-type]
        current = await wf_svc.get_states(s, wid)
        edits = [
            wf_svc.StateEdit(
                name=st.name,
                ord=st.ord,
                is_initial=st.is_initial,
                is_terminal=st.is_terminal,
                id=st.id,
            )
            for st in current
        ]
        with pytest.raises(DomainError) as exc:
            # Dropping parked -> doing leaves ``parked`` with no way out.
            await wf_svc.update_workflow(
                s,
                org_id=org,
                actor_id=user,
                workflow_id=wid,
                name="edited",
                states=edits,
                transitions=[("todo", "doing"), ("doing", "parked"), ("doing", "done")],
            )
    assert exc.value.code == MessageCode.WORKFLOW_DEAD_END
    assert exc.value.params == {"states": "parked"}
