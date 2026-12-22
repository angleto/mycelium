"""Workflow service (FR-6): default per Org, optional per-project
override, state machine. Additive in F2.3; the task state-machine
cutover is F2.4. RBAC, optimistic, i18n, audit.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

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


def allowed_next(
    states: Sequence[WorkflowState],
    transitions: Sequence[WorkflowTransition],
    current: WorkflowState | None,
) -> list[WorkflowState]:
    """The states one transition away from ``current``, in the board's order.

    The one place the answer to "where can this task go from here" is
    computed: the ``task_workflow`` read and the refusal of a move both
    take it from here, so what a caller is offered and what a refusal says
    is allowed cannot disagree.

    ``current`` of ``None`` yields nothing, which is the honest answer for
    a task sitting in no state: there is no row to read transitions from.
    It is not the same as a state with no way out, and a caller tells the
    two apart because the current state is null in one and not in the
    other.

    Ordered by ``states`` rather than by the transition table, so a board
    reads down the columns the way a person sees them."""
    if current is None:
        return []
    reachable = {tr.to_state_id for tr in transitions if tr.from_state_id == current.id}
    return [st for st in states if st.id in reachable]


async def move_params(
    session: AsyncSession,
    workflow_id: uuid.UUID,
    from_state_id: uuid.UUID,
    to_state_id: uuid.UUID,
) -> dict[str, object]:
    """What a refused move names, for the person and for the caller that
    branches on it: the state it left and the one it asked for, by name and
    by id, and where the task's workflow lets it go instead (``allowed``,
    names; ``allowed_ids``, the ids to send).

    A refusal that said only "not allowed" left the person to guess both
    the reason and the way out (task 774fed68). The names are read from
    the states themselves, so a target from another workflow, which is
    refused for that reason, is still named."""
    states = await get_states(session, workflow_id)
    by_id = {st.id: st for st in states}
    named = await states_by_ids(session, [from_state_id, to_state_id])
    nxt = allowed_next(
        states, await list_transitions(session, workflow_id), by_id.get(from_state_id)
    )
    from_st, to_st = named.get(from_state_id), named.get(to_state_id)
    return {
        "from_state": from_st.name if from_st is not None else str(from_state_id),
        "from_state_id": from_state_id,
        "to_state": to_st.name if to_st is not None else str(to_state_id),
        "to_state_id": to_state_id,
        "allowed": [st.name for st in nxt],
        "allowed_ids": [st.id for st in nxt],
    }


async def refuse_transition(
    session: AsyncSession,
    workflow_id: uuid.UUID,
    from_state_id: uuid.UUID,
    to_state_id: uuid.UUID,
) -> DomainError:
    """``TRANSITION_NOT_ALLOWED`` carrying the move it refuses
    (:func:`move_params`)."""
    return DomainError(
        MessageCode.TRANSITION_NOT_ALLOWED,
        **await move_params(session, workflow_id, from_state_id, to_state_id),
    )


async def assert_transition(
    session: AsyncSession,
    workflow_id: uuid.UUID,
    from_state_id: uuid.UUID,
    to_state_id: uuid.UUID,
) -> None:
    if not await can_transition(session, workflow_id, from_state_id, to_state_id):
        raise await refuse_transition(session, workflow_id, from_state_id, to_state_id)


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
    if (await caller_svc.current(session)).is_model:
        raise ForbiddenError(MessageCode.WORKFLOW_PERSON_ONLY)


class _Stated(Protocol):
    """A state as a caller writes it: :class:`StateSpec`, an operation's."""

    @property
    def name(self) -> str: ...
    @property
    def ord(self) -> int: ...
    @property
    def is_initial(self) -> bool: ...
    @property
    def is_terminal(self) -> bool: ...
    @property
    def is_hidden(self) -> bool: ...
    @property
    def description(self) -> str | None: ...
    @property
    def closes_work(self) -> bool | None: ...
    @property
    def checks_work(self) -> bool | None: ...
    @property
    def close_evidence(self) -> CloseEvidence | None: ...
    @property
    def awaits_start(self) -> bool | None: ...


class _StatedEdit(_Stated, Protocol):
    """A state of an edit: one the workflow has, by its id, or a new one."""

    @property
    def id(self) -> uuid.UUID | None: ...


def settle(spec: _Stated, current: WorkflowState | None = None) -> dict[str, Any]:
    """Every column ``spec`` leaves the state with, what it left out
    included. What is written, and what a person asked to confirm the edit
    reads."""
    closes = _closes_work(spec.closes_work, is_terminal=spec.is_terminal, current=current)
    return {
        "name": spec.name,
        "ord": spec.ord,
        "is_initial": spec.is_initial,
        "is_terminal": spec.is_terminal,
        "is_hidden": spec.is_hidden,
        "description": spec.description,
        "closes_work": closes,
        "checks_work": _checks_work(
            spec.checks_work, is_terminal=spec.is_terminal, closes_work=closes, current=current
        ),
        "close_evidence": _close_evidence(spec.close_evidence, current=current),
        "awaits_start": _awaits_start(
            spec.awaits_start,
            name=spec.name,
            is_initial=spec.is_initial,
            closes_work=closes,
            current=current,
        ),
    }


def check_shape(
    states: Sequence[_Stated],
    transitions: Sequence[tuple[str, str]],
    current: Mapping[uuid.UUID, WorkflowState] | None = None,
) -> None:
    """Refuse states and transitions that are no workflow together: one
    initial state, no name or transition given twice, transitions between
    the states given, each state one that can be written, and from every one
    a way to an end.

    The dead end last: a malformed state is reported as such, not as the
    dead end it may also cause. ``current``: the states the workflow has,
    by id. Without them (the arguments read, before the database is) a state
    that has an id and leaves out whether it closes the work is not judged:
    what it keeps decides."""
    names = {s.name for s in states}
    if (
        sum(1 for s in states if s.is_initial) != 1
        or len(names) != len(states)
        or len({tuple(pair) for pair in transitions}) != len(transitions)
        or any(end not in names for pair in transitions for end in pair)
    ):
        raise DomainError(MessageCode.WORKFLOW_INVALID)
    for s in states:
        given_id = getattr(s, "id", None)
        if current is None and given_id is not None and s.closes_work is None:
            continue
        settle(s, current.get(given_id) if current and given_id else None)
    _assert_every_state_finishes(states, transitions)


def _assert_every_state_finishes(
    states: Sequence[_Stated], transitions: Sequence[tuple[str, str]]
) -> None:
    """Refuse a workflow with a state from which no sequence of its
    transitions reaches a terminal state.

    A task in such a state could never be finished, and no other rule would
    notice: readiness guarantees only that some open task can START
    (theory/Ready.sym, NO_DEADLOCK), and that is progress towards completion
    only when every state leads to a terminal one. A workflow with no
    terminal state is the extreme case and is refused the same way.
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


async def _name_taken(
    session: AsyncSession, name: str, *, other_than: uuid.UUID | None = None
) -> bool:
    stmt = select(WorkflowDefinition.id).where(WorkflowDefinition.name == name)
    if other_than is not None:
        stmt = stmt.where(WorkflowDefinition.id != other_than)
    return (await session.execute(stmt.limit(1))).first() is not None


# ``admit_*``: what refuses each write whoever asks for it, read from the
# arguments and the workflow as it is now. The write asks it, and so does the
# proposal of the write, before a person is asked to confirm it
# (``Operation.admit``): one function, so the two cannot disagree (task
# 7b159e99). That the caller is a model is not among them: a model proposes
# what the person then writes.


async def admit_create(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    name: str,
    states: Sequence[_Stated],
    transitions: Sequence[tuple[str, str]],
) -> None:
    await require_role(session, org_id, actor_id, Role.admin)
    check_shape(states, transitions)
    if await _name_taken(session, name):
        raise DomainError(MessageCode.DOMAIN_ERROR)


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
    await _require_not_a_model(session)
    await admit_create(
        session,
        org_id=org_id,
        actor_id=actor_id,
        name=name,
        states=states,
        transitions=transitions,
    )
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
        st = WorkflowState(org_id=org_id, workflow_id=wf.id, **settle(spec))
        session.add(st)
        await session.flush()
        by_name[spec.name] = st.id
    for src, dst in transitions:
        session.add(
            WorkflowTransition(
                org_id=org_id,
                workflow_id=wf.id,
                from_state_id=by_name[src],
                to_state_id=by_name[dst],
            )
        )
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


async def admit_set_default(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, workflow_id: uuid.UUID
) -> WorkflowDefinition:
    await require_role(session, org_id, actor_id, Role.admin)
    return await get_workflow(session, workflow_id)


async def set_default_workflow(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    workflow_id: uuid.UUID,
) -> None:
    """Exactly one default. Promoting another keeps the >=1 invariant
    and is the supported way to retire the previous default."""
    await _require_not_a_model(session)
    wf = await admit_set_default(session, org_id=org_id, actor_id=actor_id, workflow_id=workflow_id)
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


async def admit_delete(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, workflow_id: uuid.UUID
) -> None:
    await require_role(session, org_id, actor_id, Role.admin)
    wf = await get_workflow(session, workflow_id)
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
    await _require_not_a_model(session)
    await admit_delete(session, org_id=org_id, actor_id=actor_id, workflow_id=workflow_id)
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


async def admit_update(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    workflow_id: uuid.UUID,
    name: str,
    states: Sequence[_StatedEdit],
    transitions: Sequence[tuple[str, str]],
) -> tuple[WorkflowDefinition, dict[uuid.UUID, WorkflowState]]:
    """Answers the workflow and the states it has, by id."""
    await require_role(session, org_id, actor_id, Role.admin)
    wf = await get_workflow(session, workflow_id)
    existing = {s.id: s for s in await get_states(session, workflow_id)}
    check_shape(states, transitions, existing)
    # A state is dropped only when no task is in it.
    dropped = existing.keys() - {s.id for s in states}
    if dropped:
        used = await session.execute(select(Task.id).where(Task.state_id.in_(dropped)).limit(1))
        if used.first() is not None:
            raise DomainError(MessageCode.WORKFLOW_IN_USE)
    if await _name_taken(session, name, other_than=workflow_id):
        raise DomainError(MessageCode.WORKFLOW_INVALID)
    return wf, existing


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
    await _require_not_a_model(session)
    wf, existing = await admit_update(
        session,
        org_id=org_id,
        actor_id=actor_id,
        workflow_id=workflow_id,
        name=name,
        states=states,
        transitions=transitions,
    )
    keep_ids = {s.id for s in states if s.id is not None}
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
            # A name one state leaves to another (a swap) is free before the
            # other takes it: names are unique at every statement.
            held = {existing[i].name: i for i in keep_ids & existing.keys()}
            if any(held.get(s.name, s.id) != s.id for s in states):
                for sid in held.values():
                    existing[sid].name = str(sid)
                await session.flush()
            for spec in states:
                if spec.id is not None and spec.id in existing:
                    st = existing[spec.id]
                    for column, value in settle(spec, st).items():
                        setattr(st, column, value)
                    by_name[spec.name] = st.id
                else:
                    st = WorkflowState(org_id=org_id, workflow_id=workflow_id, **settle(spec))
                    session.add(st)
                    await session.flush()
                    by_name[spec.name] = st.id
            wf.name = name
            wf.description = description
            await session.flush()
    except IntegrityError as exc:
        raise DomainError(MessageCode.WORKFLOW_INVALID) from exc
    for src, dst in transitions:
        session.add(
            WorkflowTransition(
                org_id=org_id,
                workflow_id=workflow_id,
                from_state_id=by_name[src],
                to_state_id=by_name[dst],
            )
        )
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="workflow",
        entity_id=workflow_id,
        action="update",
    )


async def admit_set_project(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_tag_id: uuid.UUID,
    workflow_id: uuid.UUID | None,
    expected_version: int,
) -> None:
    await require_role(session, org_id, actor_id, Role.admin)
    if workflow_id is not None:
        await get_workflow(session, workflow_id)
    version = await session.scalar(
        select(ProjectProfile.version).where(ProjectProfile.tag_id == project_tag_id)
    )
    if version != expected_version:
        raise ConflictError(MessageCode.CONFLICT_STALE_VERSION)


async def set_project_workflow(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    project_tag_id: uuid.UUID,
    workflow_id: uuid.UUID | None,
    expected_version: int,
) -> int:
    await _require_not_a_model(session)
    await admit_set_project(
        session,
        org_id=org_id,
        actor_id=actor_id,
        project_tag_id=project_tag_id,
        workflow_id=workflow_id,
        expected_version=expected_version,
    )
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
