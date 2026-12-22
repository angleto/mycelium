"""Writing a workflow, on the registry (ADR-0068).

A workflow decides where an agent's work needs another worker's check
(``closes_work``, ``checks_work``, ``close_evidence``), so every write to one
is a person's (``workflow.WORKFLOW_PERSON_ONLY``, docs/adr/0072).
"""

from __future__ import annotations

import uuid
from typing import Self

from pydantic import BaseModel, Field, model_validator

from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.models.workflow import CloseEvidence
from mycelium_core.operations import Kind, NullMeans, OpCtx, Target, null, operation
from mycelium_core.services import workflow as svc

WORKFLOWS = "workflows"


class StateIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    ord: int = 0
    is_initial: bool = False
    is_terminal: bool = False
    is_hidden: bool = False
    description: str | None = Field(
        None, description="What the state is for and what must hold before a task leaves it."
    )
    closes_work: bool | None = Field(
        None,
        description=(
            "The state declares the work done: an agent enters it only after another "
            "worker's check. Omitted, it follows is_terminal (a new state) or is kept."
        ),
    )
    checks_work: bool | None = Field(
        None,
        description="A checking station. Omitted, false for a new state, kept for one that exists.",
    )
    close_evidence: CloseEvidence | None = Field(
        None,
        description=(
            "What an agent names, beyond the check, to enter it: duplicate_of or "
            "person_decision. Omitted, check (new) or kept."
        ),
    )
    awaits_start: bool | None = Field(
        None,
        description=(
            "A task here has not been started: a dependency that holds it back "
            "keeps a model from moving it into work. The initial state always does. "
            "Omitted, it follows is_initial (a new state) or is kept."
        ),
    )


class StateEditIn(StateIn):
    id: uuid.UUID | None = Field(None, description="An existing state; omitted, a new one.")


class WorkflowOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None
    is_default: bool
    version: int


class WorkflowCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    states: list[StateIn] = Field(min_length=1, description="Exactly one is_initial.")
    transitions: list[tuple[str, str]] = Field(description="(from, to) state names.")
    # A workflow being created has no description to remove: a null leaves
    # it without one, and the page has nothing to show.
    description: str | None = Field(
        None, description="What the workflow is for.", json_schema_extra=null(NullMeans.keeps)
    )

    @model_validator(mode="after")
    def _is_one(self) -> Self:
        svc.check_shape(self.states, self.transitions)
        return self


def _spec(st: StateIn) -> svc.StateSpec:
    return svc.StateSpec(
        name=st.name,
        ord=st.ord,
        is_initial=st.is_initial,
        is_terminal=st.is_terminal,
        is_hidden=st.is_hidden,
        description=st.description,
        closes_work=st.closes_work,
        checks_work=st.checks_work,
        close_evidence=st.close_evidence,
        awaits_start=st.awaits_start,
    )


async def _admit_create(ctx: OpCtx, p: WorkflowCreateIn) -> None:
    await svc.admit_create(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        name=p.name,
        states=p.states,
        transitions=p.transitions,
    )


@operation(
    "workflows.create",
    domain=WORKFLOWS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=WorkflowCreateIn,
    result=WorkflowOut,
    targets=(),
    admit=_admit_create,
)
async def create_workflow(ctx: OpCtx, p: WorkflowCreateIn) -> WorkflowOut:
    """Create a workflow: its states, exactly one initial, and its allowed
    transitions. A person's act: it decides where an agent's work needs a
    check."""
    w = await svc.create_workflow(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        name=p.name,
        description=p.description,
        states=[_spec(st) for st in p.states],
        transitions=list(p.transitions),
    )
    return WorkflowOut(
        id=w.id, name=w.name, description=w.description, is_default=w.is_default, version=w.version
    )


class WorkflowUpdateIn(BaseModel):
    workflow_id: uuid.UUID
    name: str = Field(min_length=1, max_length=120)
    states: list[StateEditIn] = Field(
        min_length=1,
        description=(
            "A replace: a state left out is dropped if unused, and a description or "
            "ord not sent is cleared. closes_work, checks_work, close_evidence and "
            "awaits_start omitted are kept."
        ),
    )
    transitions: list[tuple[str, str]]
    description: str | None = Field(
        None, description="What the workflow is for.", json_schema_extra=null(NullMeans.clears)
    )

    @model_validator(mode="after")
    def _is_one(self) -> Self:
        svc.check_shape(self.states, self.transitions)
        return self


class WorkflowRefOut(BaseModel):
    workflow_id: uuid.UUID
    done: bool


async def _admit_update(ctx: OpCtx, p: WorkflowUpdateIn) -> None:
    await svc.admit_update(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        workflow_id=p.workflow_id,
        name=p.name,
        states=p.states,
        transitions=p.transitions,
    )


@operation(
    "workflows.update",
    domain=WORKFLOWS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=WorkflowUpdateIn,
    result=WorkflowRefOut,
    targets=(Target("workflow_defs", "workflow_id"), Target("workflow_states", "states.id")),
    admit=_admit_update,
)
async def update_workflow(ctx: OpCtx, p: WorkflowUpdateIn) -> WorkflowRefOut:
    """Rename a workflow, reconcile its states by id and replace its
    transitions. A person's act."""
    await svc.update_workflow(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        workflow_id=p.workflow_id,
        name=p.name,
        description=p.description,
        states=[
            svc.StateEdit(
                id=st.id,
                name=st.name,
                ord=st.ord,
                is_initial=st.is_initial,
                is_terminal=st.is_terminal,
                is_hidden=st.is_hidden,
                description=st.description,
                closes_work=st.closes_work,
                checks_work=st.checks_work,
                close_evidence=st.close_evidence,
                awaits_start=st.awaits_start,
            )
            for st in p.states
        ],
        transitions=list(p.transitions),
    )
    return WorkflowRefOut(workflow_id=p.workflow_id, done=True)


class WorkflowIn(BaseModel):
    workflow_id: uuid.UUID


async def _admit_delete(ctx: OpCtx, p: WorkflowIn) -> None:
    await svc.admit_delete(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        workflow_id=p.workflow_id,
    )


@operation(
    "workflows.delete",
    domain=WORKFLOWS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=WorkflowIn,
    result=WorkflowRefOut,
    targets=(Target("workflow_defs", "workflow_id"),),
    admit=_admit_delete,
)
async def delete_workflow(ctx: OpCtx, p: WorkflowIn) -> WorkflowRefOut:
    """Delete a workflow; refused for the default and while its states hold
    tasks. A person's act."""
    await svc.delete_workflow(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, workflow_id=p.workflow_id
    )
    return WorkflowRefOut(workflow_id=p.workflow_id, done=True)


async def _admit_set_default(ctx: OpCtx, p: WorkflowIn) -> None:
    await svc.admit_set_default(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        workflow_id=p.workflow_id,
    )


@operation(
    "workflows.set_default",
    domain=WORKFLOWS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=WorkflowIn,
    result=WorkflowRefOut,
    targets=(Target("workflow_defs", "workflow_id"),),
    admit=_admit_set_default,
)
async def set_default_workflow(ctx: OpCtx, p: WorkflowIn) -> WorkflowRefOut:
    """Make a workflow the workspace's default (there is exactly one). A
    person's act."""
    await svc.set_default_workflow(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, workflow_id=p.workflow_id
    )
    return WorkflowRefOut(workflow_id=p.workflow_id, done=True)


class ProjectWorkflowIn(BaseModel):
    project_tag_id: uuid.UUID
    expected_version: int = Field(description="The project tag's version you read.")
    workflow_id: uuid.UUID | None = Field(
        None,
        description="The override; omitted, cleared, and the default applies.",
        json_schema_extra=null(NullMeans.clears),
    )


class ProjectWorkflowOut(BaseModel):
    project_tag_id: uuid.UUID
    version: int


async def _admit_set_project(ctx: OpCtx, p: ProjectWorkflowIn) -> None:
    await svc.admit_set_project(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        project_tag_id=p.project_tag_id,
        workflow_id=p.workflow_id,
        expected_version=p.expected_version,
    )


@operation(
    "workflows.set_project",
    domain=WORKFLOWS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=ProjectWorkflowIn,
    result=ProjectWorkflowOut,
    targets=(Target("tags", "project_tag_id"), Target("workflow_defs", "workflow_id")),
    admit=_admit_set_project,
)
async def set_project_workflow(ctx: OpCtx, p: ProjectWorkflowIn) -> ProjectWorkflowOut:
    """Set or clear a project's workflow override. A person's act."""
    version = await svc.set_project_workflow(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        project_tag_id=p.project_tag_id,
        workflow_id=p.workflow_id,
        expected_version=p.expected_version,
    )
    return ProjectWorkflowOut(project_tag_id=p.project_tag_id, version=version)
