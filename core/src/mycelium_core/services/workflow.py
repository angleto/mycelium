"""Workflow service (FR-6): default per Org, optional per-project
override, state machine. Additive in F2.3; the task state-machine
cutover is F2.4. RBAC, optimistic, i18n, audit.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import ConflictError, DomainError, ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.membership import Role
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.task import Task
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.models.workflow import (
    CloseEvidence,
    WorkflowDefinition,
    WorkflowState,
    WorkflowTransition,
)
from mycelium_core.services import audit
from mycelium_core.services import caller as caller_svc
from mycelium_core.services.rbac import require_role


@dataclass(frozen=True, slots=True)
class StateSpec:
    name: str
    ord: int = 0
    is_initial: bool = False
    is_terminal: bool = False
    is_hidden: bool = False
    description: str | None = None
    # None: the state closes work exactly when it is terminal. See
    # ``_closes_work`` and migration 0029.
    closes_work: bool | None = None
    # None: a new state is not a checking station. See ``_checks_work`` and
    # migration 0030.
    checks_work: bool | None = None
    # None: a new state asks for nothing beyond the check. See
    # ``_close_evidence`` and migration 0060.
    close_evidence: CloseEvidence | None = None
    # None: see ``_awaits_start`` and migration 0088.
    awaits_start: bool | None = None


def _awaits_start(
    requested: bool | None,
    *,
    name: str,
    is_initial: bool,
    closes_work: bool,
    current: WorkflowState | None = None,
) -> bool:
    """The ``awaits_start`` a state is written with (migration 0088,
    docs/adr/0113).

    Stated, it is taken as stated. Left out, a new state awaits a start
    exactly when it is the initial one, which is what every workflow meant
    before the flag existed; an existing state keeps what it has, so a
    client that does not know the attribute does not reset a ``ready``
    somebody marked, and becomes one if the save makes it the initial
    state.

    Two refusals, each naming the state, hold what the theory proves
    (AWAITS_NEVER_CLOSES) and what the schema checks: the initial state
    always awaits a start, since a task born started would release its
    start-to-start successors; and a state that awaits a start never closes
    the work, since entering it would end work never started and realignment,
    which falls back to the initial state, could then close work."""
    if requested is not None:
        value = requested
    elif current is not None:
        value = current.awaits_start or is_initial
    else:
        value = is_initial
    if is_initial and not value:
        raise DomainError(MessageCode.WORKFLOW_INITIAL_MUST_AWAIT_START, state=name)
    if value and closes_work:
        raise DomainError(MessageCode.WORKFLOW_AWAITING_STATE_CLOSES, state=name)
    return value


def _checks_work(
    requested: bool | None,
    *,
    is_terminal: bool,
    closes_work: bool,
    current: WorkflowState | None = None,
) -> bool:
    """The ``checks_work`` a state is written with.

    A checking station is where work another worker passed on is checked,
    and ``task_leases.assert_may_close`` accepts a handoff as evidence of a
    check only into such a state. It is stated, never derived from a name:
    which station checks is what the workflow says, and a project can call
    it anything.

    Left out, a new state is not one, the safe reading: a model is asked for
    a check it could have skipped, never the reverse. An existing state
    keeps the value it has, so a client that does not know the attribute
    does not reset it.

    A state that ends the work cannot be one: a check happens before the
    close, in a state the task then leaves, and a terminal or closing state
    marked as checking would let the close accept a handoff into the very
    state it is entering."""
    if requested is not None:
        value = requested
    elif current is not None:
        value = current.checks_work
    else:
        value = False
    if value and (is_terminal or closes_work):
        raise DomainError(MessageCode.WORKFLOW_INVALID)
    return value


def _close_evidence(
    requested: CloseEvidence | None, *, current: WorkflowState | None = None
) -> str:
    """The ``close_evidence`` a state is written with: as stated; left out,
    what an existing state has, so a client that does not know the attribute
    does not reset it; ``check`` for a new state. Read only when the state
    closes the work (``task_leases.assert_may_close``)."""
    if requested is not None:
        return CloseEvidence(requested).value
    if current is not None:
        return current.close_evidence
    return CloseEvidence.check.value


def _closes_work(
    requested: bool | None, *, is_terminal: bool, current: WorkflowState | None = None
) -> bool:
    """The ``closes_work`` a state is written with.

    Stated, it is taken as stated. Left out, a new state closes work when it
    is terminal, the safe reading (a model is asked for a check it could
    have skipped, never the reverse). An existing state keeps the value it
    has, because a client that does not know the attribute -- an older web
    app saving the editor -- must not reset a ``wontfix`` somebody turned off;
    unless the save changes whether the state is terminal, in which case the
    old value described a different state and it is derived again."""
    if requested is not None:
        return requested
    if current is not None and current.is_terminal == is_terminal:
        return current.closes_work
    return is_terminal


async def get_default_workflow(session: AsyncSession, org_id: uuid.UUID) -> WorkflowDefinition:
    wf = (
        await session.execute(
            select(WorkflowDefinition).where(WorkflowDefinition.is_default.is_(True))
        )
    ).scalar_one_or_none()
    if wf is None:
        raise DomainError(MessageCode.WORKFLOW_NOT_FOUND)
    return wf


async def resolve_effective_workflow(
    session: AsyncSession,
    org_id: uuid.UUID,
    project_tag_id: uuid.UUID | None = None,
) -> WorkflowDefinition:
    if project_tag_id is not None:
        wf_id = (
            await session.execute(
                select(ProjectProfile.workflow_id).where(ProjectProfile.tag_id == project_tag_id)
            )
        ).scalar_one_or_none()
        if wf_id is not None:
            wf = (
                await session.execute(
                    select(WorkflowDefinition).where(WorkflowDefinition.id == wf_id)
                )
            ).scalar_one_or_none()
            if wf is not None:
                return wf
    return await get_default_workflow(session, org_id)


async def list_workflows(session: AsyncSession, org_id: uuid.UUID) -> list[WorkflowDefinition]:
    return list(
        (await session.execute(select(WorkflowDefinition).order_by(WorkflowDefinition.name)))
        .scalars()
        .all()
    )


async def get_workflow(session: AsyncSession, workflow_id: uuid.UUID) -> WorkflowDefinition:
    """One workflow by id, or ``WORKFLOW_NOT_FOUND``. RLS scopes the
    lookup to the caller's org, so an id from another tenant is simply
    absent rather than readable."""
    wf = (
        await session.execute(
            select(WorkflowDefinition).where(WorkflowDefinition.id == workflow_id)
        )
    ).scalar_one_or_none()
    if wf is None:
        raise DomainError(MessageCode.WORKFLOW_NOT_FOUND)
    return wf


async def get_states(session: AsyncSession, workflow_id: uuid.UUID) -> list[WorkflowState]:
    return list(
        (
            await session.execute(
                select(WorkflowState)
                .where(WorkflowState.workflow_id == workflow_id)
                .order_by(WorkflowState.ord)
            )
        )
        .scalars()
        .all()
    )


async def states_by_ids(
    session: AsyncSession, state_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, WorkflowState]:
    """Resolve a batch of state ids to their ``WorkflowState`` rows (name,
    workflow_id, terminal flag), keyed by id. Enriches task listings so an
    agent reads a task's state NAME and its workflow directly, instead of a
    per-task lookup or inferring the state set from existing tasks. RLS scopes
    to the org; unknown ids are simply absent from the result."""
    if not state_ids:
        return {}
    rows = (
        (await session.execute(select(WorkflowState).where(WorkflowState.id.in_(set(state_ids)))))
        .scalars()
        .all()
    )
    return {st.id: st for st in rows}


async def list_transitions(
    session: AsyncSession, workflow_id: uuid.UUID
) -> list[WorkflowTransition]:
    """The allowed (from -> to) edges of a workflow. Lets the UI offer
    only legal next states instead of probing the backend per click."""
    return list(
        (
            await session.execute(
                select(WorkflowTransition).where(WorkflowTransition.workflow_id == workflow_id)
            )
        )
        .scalars()
        .all()
    )


async def get_initial_state(session: AsyncSession, workflow_id: uuid.UUID) -> WorkflowState:
    st = (
        await session.execute(
            select(WorkflowState).where(
                WorkflowState.workflow_id == workflow_id,
                WorkflowState.is_initial.is_(True),
            )
        )
    ).scalar_one_or_none()
    if st is None:
        raise DomainError(MessageCode.WORKFLOW_INVALID)
    return st


async def can_transition(
    session: AsyncSession,
    workflow_id: uuid.UUID,
    from_state_id: uuid.UUID,
    to_state_id: uuid.UUID,
) -> bool:
    row = (
        await session.execute(
            select(WorkflowTransition.id).where(
                WorkflowTransition.workflow_id == workflow_id,
                WorkflowTransition.from_state_id == from_state_id,
                WorkflowTransition.to_state_id == to_state_id,
            )
        )
    ).scalar_one_or_none()
    return row is not None


async def assert_transition(
    session: AsyncSession,
    workflow_id: uuid.UUID,
    from_state_id: uuid.UUID,
    to_state_id: uuid.UUID,
) -> None:
    if not await can_transition(session, workflow_id, from_state_id, to_state_id):
        raise DomainError(MessageCode.TRANSITION_NOT_ALLOWED)


async def _require_not_a_model(session: AsyncSession) -> None:
    """Writing a workflow is a person's act (or the system's, on rules a
    person set). Every write below asks this, whichever surface it came from.

    The workflow is what governs the agents: which state declares the work
    done (``closes_work``) and so where ``task_leases.assert_may_close``
    asks for another worker's check, which state a task is born in, which
    arcs exist. An agent that could edit it could clear ``closes_work`` on
    ``done`` and close its own work, or make the initial state a closing
    one and have every new task born done. Narrowing the refusal to the
    edits that weaken the guard was rejected: an agent could still create a
    workflow whose finished state is an ordinary one and point the project
    at it. ``workflows:write`` was retired from the scope catalogue in the
    same change (migration 0029), so no grant promises what this refuses.
    """
    await caller_svc.require_person_act(
        session, ForbiddenError(MessageCode.WORKFLOW_PERSON_ONLY), system_passes=True
    )


def _assert_every_state_finishes(
    states: Sequence[StateSpec | StateEdit], transitions: Sequence[tuple[str, str]]
) -> None:
    """Refuse a workflow with a state from which no sequence of its
    transitions reaches a terminal state.

    A task in such a state could never be finished, and no other rule would
    notice: readiness guarantees only that some open task can START
    (theory/Ready.sym, NO_DEADLOCK), and that is progress towards completion
    only when every state leads to a terminal one. A workflow with no
    terminal state is the extreme case and is refused the same way.
    Transitions naming an unknown state are left to the caller's own check.
    """
    finishes = {s.name for s in states if s.is_terminal}
    grew = True
    while grew:
        grew = False
        for src, dst in transitions:
            if dst in finishes and src not in finishes:
                finishes.add(src)
                grew = True
    stuck = [s.name for s in states if s.name not in finishes]
    if stuck:
        raise DomainError(MessageCode.WORKFLOW_DEAD_END, states=", ".join(stuck))


async def create_workflow(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    name: str,
    states: list[StateSpec],
    transitions: list[tuple[str, str]],
    description: str | None = None,
) -> WorkflowDefinition:
    await require_role(session, org_id, actor_id, Role.admin)
    await _require_not_a_model(session)
    if sum(1 for s in states if s.is_initial) != 1:
        raise DomainError(MessageCode.WORKFLOW_INVALID)
    wf = WorkflowDefinition(
        org_id=org_id,
        name=name,
        description=description,
        is_default=False,
    )
    try:
        async with session.begin_nested():
            session.add(wf)
            await session.flush()
    except IntegrityError as exc:
        raise DomainError(MessageCode.DOMAIN_ERROR) from exc
    by_name: dict[str, uuid.UUID] = {}
    for spec in states:
        closes = _closes_work(spec.closes_work, is_terminal=spec.is_terminal)
        st = WorkflowState(
            org_id=org_id,
            workflow_id=wf.id,
            name=spec.name,
            ord=spec.ord,
            is_initial=spec.is_initial,
            is_terminal=spec.is_terminal,
            closes_work=closes,
            checks_work=_checks_work(
                spec.checks_work, is_terminal=spec.is_terminal, closes_work=closes
            ),
            close_evidence=_close_evidence(spec.close_evidence),
            awaits_start=_awaits_start(
                spec.awaits_start,
                name=spec.name,
                is_initial=spec.is_initial,
                closes_work=closes,
            ),
            is_hidden=spec.is_hidden,
            description=spec.description,
        )
        session.add(st)
        await session.flush()
        by_name[spec.name] = st.id
    for src, dst in transitions:
        if src not in by_name or dst not in by_name:
            raise DomainError(MessageCode.WORKFLOW_INVALID)
        session.add(
            WorkflowTransition(
                org_id=org_id,
                workflow_id=wf.id,
                from_state_id=by_name[src],
                to_state_id=by_name[dst],
            )
        )
    # After the structural checks above, so a malformed state is reported as
    # such rather than as the dead end it may also cause.
    _assert_every_state_finishes(states, transitions)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="workflow",
        entity_id=wf.id,
        action="create",
    )
    return wf


@dataclass(frozen=True, slots=True)
class StateEdit:
    name: str
    ord: int = 0
    is_initial: bool = False
    is_terminal: bool = False
    is_hidden: bool = False
    description: str | None = None
    id: uuid.UUID | None = None  # None = new state
    closes_work: bool | None = None  # None: see ``_closes_work``
    checks_work: bool | None = None  # None: see ``_checks_work``
    close_evidence: CloseEvidence | None = None  # None: see ``_close_evidence``
    awaits_start: bool | None = None  # None: see ``_awaits_start``


async def set_default_workflow(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    workflow_id: uuid.UUID,
) -> None:
    """Exactly one default. Promoting another keeps the >=1 invariant
    and is the supported way to retire the previous default."""
    await require_role(session, org_id, actor_id, Role.admin)
    await _require_not_a_model(session)
    wf = (
        await session.execute(
            select(WorkflowDefinition).where(WorkflowDefinition.id == workflow_id)
        )
    ).scalar_one_or_none()
    if wf is None:
        raise DomainError(MessageCode.WORKFLOW_NOT_FOUND)
    await session.execute(
        update(WorkflowDefinition)
        .where(WorkflowDefinition.is_default.is_(True))
        .values(is_default=False)
    )
    wf.is_default = True
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="workflow",
        entity_id=workflow_id,
        action="set_default",
    )
    # Every project without a workflow of its own now follows this one, and
    # its tasks with it (task e052b320). Lazy import: tasks imports us.
    from mycelium_core.services import tasks as tasks_svc

    await tasks_svc.realign_states(
        session, org_id=org_id, actor_id=actor_id, cause="default_workflow_changed"
    )


async def delete_workflow(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    workflow_id: uuid.UUID,
) -> None:
    """Refused for the default (pick another default first: keeps the
    >=1 invariant) and for a workflow whose states still hold tasks.
    Project overrides pointing here fall back to the default."""
    await require_role(session, org_id, actor_id, Role.admin)
    await _require_not_a_model(session)
    wf = (
        await session.execute(
            select(WorkflowDefinition).where(WorkflowDefinition.id == workflow_id)
        )
    ).scalar_one_or_none()
    if wf is None:
        raise DomainError(MessageCode.WORKFLOW_NOT_FOUND)
    if wf.is_default:
        raise DomainError(MessageCode.WORKFLOW_IN_USE)
    in_use = (
        await session.execute(
            select(func.count())
            .select_from(Task)
            .join(WorkflowState, WorkflowState.id == Task.state_id)
            .where(WorkflowState.workflow_id == workflow_id)
        )
    ).scalar_one()
    if in_use:
        raise DomainError(MessageCode.WORKFLOW_IN_USE)
    await session.execute(
        update(ProjectProfile)
        .where(ProjectProfile.workflow_id == workflow_id)
        .values(workflow_id=None)
    )
    await session.execute(
        delete(WorkflowTransition).where(WorkflowTransition.workflow_id == workflow_id)
    )
    await session.execute(delete(WorkflowState).where(WorkflowState.workflow_id == workflow_id))
    await session.execute(delete(WorkflowDefinition).where(WorkflowDefinition.id == workflow_id))
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="workflow",
        entity_id=workflow_id,
        action="delete",
    )


async def update_workflow(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    workflow_id: uuid.UUID,
    name: str,
    states: list[StateEdit],
    transitions: list[tuple[str, str]],
    description: str | None = None,
) -> None:
    """Rename + reconcile states (match by id; new ones inserted; ones
    dropped only if no task uses them) + replace transitions. Exactly
    one initial state."""
    await require_role(session, org_id, actor_id, Role.admin)
    await _require_not_a_model(session)
    wf = (
        await session.execute(
            select(WorkflowDefinition).where(WorkflowDefinition.id == workflow_id)
        )
    ).scalar_one_or_none()
    if wf is None:
        raise DomainError(MessageCode.WORKFLOW_NOT_FOUND)
    if sum(1 for s in states if s.is_initial) != 1:
        raise DomainError(MessageCode.WORKFLOW_INVALID)
    existing = {s.id: s for s in await get_states(session, workflow_id)}
    keep_ids = {s.id for s in states if s.id is not None}
    # Drop removed states only when no task references them.
    for sid in existing:
        if sid in keep_ids:
            continue
        used = (
            await session.execute(
                select(func.count()).select_from(Task).where(Task.state_id == sid)
            )
        ).scalar_one()
        if used:
            raise DomainError(MessageCode.WORKFLOW_IN_USE)
    # Transitions reference states; rebuild them after states settle.
    await session.execute(
        delete(WorkflowTransition).where(WorkflowTransition.workflow_id == workflow_id)
    )
    for sid in existing:
        if sid not in keep_ids:
            await session.execute(delete(WorkflowState).where(WorkflowState.id == sid))
    by_name: dict[str, uuid.UUID] = {}
    try:
        async with session.begin_nested():
            for spec in states:
                if spec.id is not None and spec.id in existing:
                    st = existing[spec.id]
                    closes = _closes_work(
                        spec.closes_work, is_terminal=spec.is_terminal, current=st
                    )
                    st.checks_work = _checks_work(
                        spec.checks_work,
                        is_terminal=spec.is_terminal,
                        closes_work=closes,
                        current=st,
                    )
                    st.awaits_start = _awaits_start(
                        spec.awaits_start,
                        name=spec.name,
                        is_initial=spec.is_initial,
                        closes_work=closes,
                        current=st,
                    )
                    st.closes_work = closes
                    st.close_evidence = _close_evidence(spec.close_evidence, current=st)
                    st.name = spec.name
                    st.ord = spec.ord
                    st.is_initial = spec.is_initial
                    st.is_terminal = spec.is_terminal
                    st.is_hidden = spec.is_hidden
                    st.description = spec.description
                    by_name[spec.name] = st.id
                else:
                    closes = _closes_work(spec.closes_work, is_terminal=spec.is_terminal)
                    st = WorkflowState(
                        org_id=org_id,
                        workflow_id=workflow_id,
                        name=spec.name,
                        ord=spec.ord,
                        is_initial=spec.is_initial,
                        is_terminal=spec.is_terminal,
                        closes_work=closes,
                        checks_work=_checks_work(
                            spec.checks_work, is_terminal=spec.is_terminal, closes_work=closes
                        ),
                        close_evidence=_close_evidence(spec.close_evidence),
                        awaits_start=_awaits_start(
                            spec.awaits_start,
                            name=spec.name,
                            is_initial=spec.is_initial,
                            closes_work=closes,
                        ),
                        is_hidden=spec.is_hidden,
                        description=spec.description,
                    )
                    session.add(st)
                    await session.flush()
                    by_name[spec.name] = st.id
            wf.name = name
            wf.description = description
            await session.flush()
    except IntegrityError as exc:
        raise DomainError(MessageCode.WORKFLOW_INVALID) from exc
    for src, dst in transitions:
        if src not in by_name or dst not in by_name:
            raise DomainError(MessageCode.WORKFLOW_INVALID)
        session.add(
            WorkflowTransition(
                org_id=org_id,
                workflow_id=workflow_id,
                from_state_id=by_name[src],
                to_state_id=by_name[dst],
            )
        )
    # After the structural checks above, so a malformed state is reported as
    # such rather than as the dead end it may also cause.
    _assert_every_state_finishes(states, transitions)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="workflow",
        entity_id=workflow_id,
        action="update",
    )


async def set_project_workflow(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_tag_id: uuid.UUID,
    workflow_id: uuid.UUID | None,
    expected_version: int,
) -> int:
    await require_role(session, org_id, actor_id, Role.admin)
    await _require_not_a_model(session)
    if workflow_id is not None:
        exists = (
            await session.execute(
                select(WorkflowDefinition.id).where(WorkflowDefinition.id == workflow_id)
            )
        ).scalar_one_or_none()
        if exists is None:
            raise DomainError(MessageCode.WORKFLOW_NOT_FOUND)
    result = await session.execute(
        update(ProjectProfile)
        .where(
            ProjectProfile.tag_id == project_tag_id,
            ProjectProfile.version == expected_version,
        )
        .values(
            workflow_id=workflow_id,
            version=ProjectProfile.version + 1,
        )
        .returning(ProjectProfile.version)
    )
    row = result.first()
    if row is None:
        raise ConflictError(MessageCode.CONFLICT_STALE_VERSION)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="project",
        entity_id=project_tag_id,
        action="set_workflow",
    )
    # The project's tasks follow its workflow (task e052b320). Lazy import:
    # tasks imports us.
    from mycelium_core.services import tasks as tasks_svc

    await tasks_svc.realign_states(
        session,
        org_id=org_id,
        actor_id=actor_id,
        cause="project_workflow_changed",
        project_tag_id=project_tag_id,
    )
    return int(row[0])


async def effective_workflow_for_task(
    session: AsyncSession, org_id: uuid.UUID, task_id: uuid.UUID
) -> WorkflowDefinition:
    """A task's effective workflow = the project override of its
    project-kind tag (if any), else the Org default (FR-6)."""
    project_tag_id = (
        await session.execute(
            select(Tag.id)
            .join(TaskTag, TaskTag.tag_id == Tag.id)
            .where(
                TaskTag.task_id == task_id,
                Tag.kind == TagKind.project,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return await resolve_effective_workflow(session, org_id, project_tag_id)


async def counterpart_state(
    session: AsyncSession, old: WorkflowState, workflow_id: uuid.UUID
) -> WorkflowState:
    """Where a task in ``old`` goes when its effective workflow becomes
    ``workflow_id``, which does not contain ``old``.

    A task's state must belong to its effective workflow: ``set_state`` asks
    for a transition of that workflow out of the current state, so a task
    left in a state of another workflow can never move again
    (theory/Workflow.sym, MOVE_BREAKS and SETPWF_BREAKS). Any state of the
    new workflow restores that (FSTEP_KEEPS asks nothing more), and the
    choice among them keeps what the old state said about the work:

    - a state of the same name, the same terminal flag and the same
      ``awaits_start``, when there is one: the two workflows mean the same
      station. A same-named state that disagrees on whether the task has
      been started is not the same station: matched, it would turn a task
      waiting for its start into a started one, releasing its start-to-start
      successors and bypassing the start gate, or the reverse (migration
      0088, theory/Pull.sym);
    - a terminal state for a task that was in a terminal one, preferring one
      that agrees on ``closes_work``, lowest ``ord`` first: finished or
      dropped work is not reopened by a change of configuration;
    - otherwise the initial state.

    A non-terminal state never maps to a terminal one, so the move never
    completes work, and the completion fan-out of ``set_state`` has nothing
    to do here. A state that does not close work never maps to one that
    does, whatever the names say, for every caller: closing work is a move
    the close guard asks about (``task_leases.assert_may_close``), and this
    one asks nothing. A same-named state that closes work in the new
    workflow, ``closes_work`` being allowed on a non-terminal state, let an
    author close its own work by moving the task to another project (fifth
    verification of task b871a510; theory/Close.sym, REALIGN). Such a task
    goes to the initial state, or, when the initial state closes work too,
    to the first state by order that does not; a workflow with none is
    refused. Since migration 0088 the initial state never closes work, so
    that last branch is reached by no workflow the schema admits.

    So a task that awaits its start never lands in a state that does not,
    unless both are terminal: the same name needs the same flag, a
    non-terminal state never maps to a terminal one, and the initial state
    always awaits a start (theory/Pull.sym, REALIGN_KEEPS_WAITING).
    """
    states = await get_states(session, workflow_id)

    def allowed(st: WorkflowState) -> bool:
        return old.closes_work or not st.closes_work

    for st in states:
        if (
            st.name == old.name
            and st.is_terminal == old.is_terminal
            and st.awaits_start == old.awaits_start
            and allowed(st)
        ):
            return st
    if old.is_terminal:
        terminals = [st for st in states if st.is_terminal and allowed(st)]
        agreeing = [st for st in terminals if st.closes_work == old.closes_work]
        if agreeing or terminals:
            return (agreeing or terminals)[0]
    initial = await get_initial_state(session, workflow_id)
    if allowed(initial):
        return initial
    fallback = next((st for st in states if allowed(st)), None)
    if fallback is None:
        raise DomainError(MessageCode.WORKFLOW_INVALID)
    return fallback


async def misaligned_task_ids(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    project_tag_id: uuid.UUID | None = None,
) -> list[uuid.UUID]:
    """The tasks whose state is not in their effective workflow, the
    project's override or else the default (the rule of
    ``resolve_effective_workflow``), deleted and archived ones included: a
    restored task must be able to move. ``project_tag_id`` narrows it to the
    tasks of one project."""
    default_id = (await get_default_workflow(session, org_id)).id
    project = (
        select(TaskTag.task_id, TaskTag.tag_id, ProjectProfile.workflow_id)
        .join(Tag, Tag.id == TaskTag.tag_id)
        .outerjoin(ProjectProfile, ProjectProfile.tag_id == Tag.id)
        .where(Tag.kind == TagKind.project)
        .subquery()
    )
    stmt = (
        select(Task.id)
        .join(WorkflowState, WorkflowState.id == Task.state_id)
        .outerjoin(project, project.c.task_id == Task.id)
        .where(WorkflowState.workflow_id != func.coalesce(project.c.workflow_id, default_id))
    )
    if project_tag_id is not None:
        stmt = stmt.where(project.c.tag_id == project_tag_id)
    return list((await session.execute(stmt.order_by(Task.id))).scalars().all())


async def state_in_workflow(
    session: AsyncSession, workflow_id: uuid.UUID, state_id: uuid.UUID
) -> bool:
    row = (
        await session.execute(
            select(WorkflowState.id).where(
                WorkflowState.id == state_id,
                WorkflowState.workflow_id == workflow_id,
            )
        )
    ).scalar_one_or_none()
    return row is not None
