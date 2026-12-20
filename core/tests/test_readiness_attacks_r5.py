"""Fifth verification of task afe570cd: Ready.sym's rule has no project in it.

Ready.sym's "held back" is ``?p. ~dl p /\\ ((FS p t /\\ ~tm p) \\/ ...)``: any
predecessor, wherever it lives. ``add_dependency`` accepts a predecessor in
another project than its successor's, and in a project with its own
workflow. In the graphs of the tests that name PROGRESS, NO_DEADLOCK,
PROGRESS_KEEPS_READY and REOPEN_HOLDS_BACK the only predecessor in another
project, or in another workflow, is the born-finished SS one, which never
holds back; so a ``held_back`` that ignores such predecessors
(theory/verify-afe570cd-r5/mutants_r5.sh, F4-CROSS-PROJECT and
F5-CROSS-WORKFLOW) leaves them green: observed on 2026-12-12, 8 passed under
each. This test is green on the code and red under each.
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
from mycelium_core.services import dependencies as dep_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.taxonomy import create_project


async def test_an_open_fs_predecessor_in_another_project_holds_its_successor_back() -> None:
    org, user = await _workspace()
    async with tenant_session(str(org), str(user), **_PERSON) as s:
        # Another project on the default workflow.
        plain = await create_project(s, org_id=org, actor_id=user, name=uuid.uuid4().hex[:8])
        # Another project on a workflow of its own, the task left open in it.
        wid = (
            await wf_svc.create_workflow(
                s,
                org_id=org,
                actor_id=user,
                name=f"wf-{uuid.uuid4().hex[:8]}",
                states=[
                    wf_svc.StateSpec(name="todo", ord=0, is_initial=True),
                    wf_svc.StateSpec(name="done", ord=1, is_terminal=True),
                ],
                transitions=[("todo", "done")],
            )
        ).id
        own = await create_project(s, org_id=org, actor_id=user, name=uuid.uuid4().hex[:8])
        version = (
            await s.execute(select(ProjectProfile.version).where(ProjectProfile.tag_id == own.id))
        ).scalar_one()
        await wf_svc.set_project_workflow(
            s,
            org_id=org,
            actor_id=user,
            project_tag_id=own.id,
            workflow_id=wid,
            expected_version=version,
        )
        for project in (plain.id, own.id):
            pred = await tasks_svc.create_task(
                s, org_id=org, actor_id=user, title="before", tag_ids=[project]
            )
            succ = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="after")
            await dep_svc.add_dependency(
                s,
                org_id=org,
                actor_id=user,
                predecessor_id=pred.id,
                successor_id=succ.id,
                type=DependencyType.FS,
                reason="the order of the work",
            )
            # Ready.sym: FS p t /\ ~tm p /\ ~dl p holds t back, whatever
            # project p is in.
            blocked = await dep_svc.blocked_task_ids(s, org_id=org, node_ids={succ.id})
            assert blocked == {succ.id}, f"predecessor in project {project}"
