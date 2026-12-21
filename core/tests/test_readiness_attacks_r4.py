"""Fourth verification of task afe570cd: the SS conjunct ``~tm p`` of Ready.sym.

Ready.sym's "held back" for SS reads ``~st p /\\ iq p /\\ ~tm p``, and
NO_DEADLOCK needs the last conjunct: a predecessor that holds back must be
open, or the walk back from a held task may reach no open task at all. The
code's ``readiness.holds_back`` carries it as
``predecessor_state.is_terminal.is_(False)`` in the SS branch.

The conjunct decides only for a state that is both initial and terminal, and
the services build one: ``workflow.create_workflow`` asks for exactly one
initial state and for every state to reach a terminal one, and a single state
that is both satisfies both. A task created in a project on such a workflow
is finished (``tm p``) and not started, in its initial state. The tests that
name PROGRESS, NO_DEADLOCK and PROGRESS_KEEPS_READY only use the default
workflow, where no state is both, so with the SS ``is_terminal`` conjunct
removed (theory/verify-afe570cd-r3/mutants_r3.sh, R3-SS-TERMINAL) they stay
green. This test is green on the code and red under that mutant.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from test_readiness import (  # type: ignore[import-not-found]  # noqa: F401 -- fixture reused
    _PERSON,
    _embedder,
    _workspace,
)

from mycelium_core.db import tenant_session
from mycelium_core.models.dependency import DependencyType
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.models.task import Task
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import dependencies as dep_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.taxonomy import create_project


async def test_an_ss_predecessor_in_a_state_both_initial_and_terminal_holds_nothing_back() -> None:
    org, user = await _workspace()
    async with tenant_session(str(org), str(user), **_PERSON) as s:
        wid = (
            await wf_svc.create_workflow(
                s,
                org_id=org,
                actor_id=user,
                name=f"wf-{uuid.uuid4().hex[:8]}",
                states=[
                    wf_svc.StateSpec(
                        name="noted", ord=0, is_initial=True, is_terminal=True, closes_work=False
                    )
                ],
                transitions=[],
            )
        ).id
        p = await create_project(s, org_id=org, actor_id=user, name=uuid.uuid4().hex[:8])
        version = (
            await s.execute(select(ProjectProfile.version).where(ProjectProfile.tag_id == p.id))
        ).scalar_one()
        await wf_svc.set_project_workflow(
            s,
            org_id=org,
            actor_id=user,
            project_tag_id=p.id,
            workflow_id=wid,
            expected_version=version,
        )
        pred = await tasks_svc.create_task(
            s, org_id=org, actor_id=user, title="noted", tag_ids=[p.id]
        )
        flags = (
            await s.execute(
                select(WorkflowState.is_initial, WorkflowState.is_terminal, Task.actual_start)
                .join(Task, Task.state_id == WorkflowState.id)
                .where(Task.id == pred.id)
            )
        ).one()
        assert tuple(flags) == (True, True, None), "initial, finished, not started"
        succ = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="after")
        await dep_svc.add_dependency(
            s,
            org_id=org,
            actor_id=user,
            predecessor_id=pred.id,
            successor_id=succ.id,
            type=DependencyType.SS,
            reason="the order of the work",
        )
        # Ready.sym: SS holds back only a predecessor with ~tm p. This one is
        # finished, so the successor is free.
        assert await dep_svc.blocked_task_ids(s, org_id=org, node_ids={succ.id}) == set()
