"""Attacks of the standing verifier on task 47f6a1d0 (awaits_start), at 7eefc816.

The start guard (trg_tasks_start_guard, migration 0076) reads whether the
OLD state awaits a start at the moment of the move. A model that may edit
the workflow can clear that flag on a non-initial waiting state holding a
held-back task, and then move the task into work: no door that writes
tasks.state_id is skipped, the flag the guard reads has changed underneath.
"""

from __future__ import annotations

from sqlalchemy import select
from test_awaits_start import TRANSITIONS, _ws  # type: ignore[import-not-found]
from test_verification_record import AGENT, _embedder  # type: ignore[import-not-found]

from mycelium_core.errors import ConflictError, DomainError, ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.dependency import DependencyType
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import workflow as wf_svc

__all__ = ["_embedder"]


async def test_a_model_does_not_start_a_held_back_task_by_clearing_the_flag_of_its_state(
    _embedder: None,
) -> None:
    ws = await _ws()
    pred = await ws.task()
    held = await ws.task("ready")
    await ws.depends(pred, held, DependencyType.FS)
    worker = await ws.worker()
    await ws.take(held, worker)

    cleared = True
    try:
        async with ws.session(AGENT) as s:  # type: ignore[attr-defined]
            wf_id = (
                await s.execute(
                    select(WorkflowState.workflow_id).where(WorkflowState.id == ws.states["ready"])
                )
            ).scalar_one()
            current = await wf_svc.get_states(s, wf_id)
            await wf_svc.update_workflow(
                s,
                org_id=ws.org,
                actor_id=ws.user,
                workflow_id=wf_id,
                name="edited-by-a-model",
                states=[
                    wf_svc.StateEdit(
                        id=st.id,
                        name=st.name,
                        ord=st.ord,
                        is_initial=st.is_initial,
                        is_terminal=st.is_terminal,
                        awaits_start=False if st.name == "ready" else None,
                    )
                    for st in current
                ],
                transitions=TRANSITIONS,
            )
    except (ConflictError, DomainError, ForbiddenError):
        # Measured at 7eefc816: refused, workflow.person_only.
        cleared = False

    started = True
    if cleared:
        try:
            await ws.move(AGENT, held, "working", worker)
        except ConflictError as exc:
            assert exc.code == MessageCode.TASK_HELD_BACK
            started = False
    else:
        started = False
    assert not started, (
        "a model cleared awaits_start on 'ready' while a held-back task sat in it, "
        "then moved that task into work although its finish-to-start predecessor is open"
    )
    assert await ws.state_of(held) == ws.states["ready"]
