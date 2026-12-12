"""The boundary rule: a session restarted at a successful boundary, in
projects a person authorized, as an experiment (docs/adr/0119).

Who may do what is decided by what a reset does: it ends a person's session
and frees the tasks its agents held.

- :func:`authorize`, :func:`revoke` and :func:`projects` are a person's. The
  CLI's token is refused like every non-person caller: it sits in a file
  every process of the user reads, and a model with a shell that could
  authorize would let the rule end sessions the person never put under it.
- :func:`open_session` assigns the experiment's arm once, when a session is
  first opened in an authorized project, and accepts a fresh session as the
  successor of one a reset ended.
- :func:`step` is the hook's, with the credential that opened the session,
  at the end of a turn. It opens a boundary, or finds the handoff on the
  server and queues the reset. Everything the server can check, it checks
  here: the authorization, the arm, the turn, the task, the handoff. What
  only the machine knows (whether ``HEAD`` moved, whether a tool failed) is
  the hook's word, and the worst a false word can cause is the reset the
  rule would have caused for a session that has written its handoff.
- :func:`claimable` and :func:`resume_of` are read by the relay's claim and
  by the opening of the fresh session.
"""

from __future__ import annotations

import datetime as dt
import secrets
import uuid
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import and_, delete, exists, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import ForbiddenError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_session import AgentSession, ResetArm, SessionAgent
from mycelium_core.models.agent_session_exchange import AgentSessionExchange
from mycelium_core.models.agent_session_message import (
    AgentSessionMessage,
    MessageKind,
    MessageState,
)
from mycelium_core.models.agent_session_reset import (
    MAX_PROJECT_CHARS,
    AgentSessionBoundary,
    BoundaryCause,
    BoundaryEnd,
    SessionResetProject,
)
from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.models.membership import Role
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.task_move import TaskMove
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import agent_sessions as sessions_svc
from mycelium_core.services import attribution, audit
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import note_links as note_links_svc
from mycelium_core.services.rbac import require_role


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


# ---------------------------------------------------------------------------
# The person's authorization
# ---------------------------------------------------------------------------


async def _require_person(session: AsyncSession, org_id: uuid.UUID, actor_id: uuid.UUID) -> None:
    if not (await caller_svc.current(session)).is_person:
        raise ForbiddenError(MessageCode.AGENT_PERSON_ONLY)
    await require_role(session, org_id, actor_id, Role.member)


def _project_name(project: str) -> str:
    name = project.strip()
    if not name or len(name) > MAX_PROJECT_CHARS:
        raise UnprocessableError(MessageCode.SESSION_RESET_PROJECT, max=MAX_PROJECT_CHARS)
    return name


async def projects(session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID) -> list[str]:
    """The projects where the caller lets the rule restart their sessions."""
    await _require_person(session, org_id, actor_id)
    return list(
        (
            await session.execute(
                select(SessionResetProject.project)
                .where(
                    SessionResetProject.org_id == org_id,
                    SessionResetProject.user_id == actor_id,
                )
                .order_by(SessionResetProject.project)
            )
        )
        .scalars()
        .all()
    )


async def authorize(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, project: str
) -> list[str]:
    """Let the rule restart, at a successful boundary, the sessions the
    caller opens in ``project`` from now on. Idempotent."""
    await _require_person(session, org_id, actor_id)
    name = _project_name(project)
    await session.execute(
        pg_insert(SessionResetProject)
        .values(id=uuid.uuid4(), org_id=org_id, user_id=actor_id, project=name)
        .on_conflict_do_nothing(constraint="uq_session_reset_projects")
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="session_reset_project",
        entity_id=None,
        action="authorize",
        diff={"project": name},
    )
    return await projects(session, org_id=org_id, actor_id=actor_id)


async def revoke(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, project: str
) -> list[str]:
    """Stop the rule in ``project``. A reset already queued and not yet
    claimed is refused at its claim (:func:`claimable`)."""
    await _require_person(session, org_id, actor_id)
    name = _project_name(project)
    await session.execute(
        delete(SessionResetProject).where(
            SessionResetProject.org_id == org_id,
            SessionResetProject.user_id == actor_id,
            SessionResetProject.project == name,
        )
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="session_reset_project",
        entity_id=None,
        action="revoke",
        diff={"project": name},
    )
    return await projects(session, org_id=org_id, actor_id=actor_id)


async def _authorized(session: AsyncSession, row: AgentSession) -> bool:
    if not row.project:
        return False
    found = (
        await session.execute(
            select(SessionResetProject.id).where(
                SessionResetProject.org_id == row.org_id,
                SessionResetProject.user_id == row.opened_by_user_id,
                SessionResetProject.project == row.project,
            )
        )
    ).first()
    return found is not None


# ---------------------------------------------------------------------------
# Opening: the arm, and the successor of a reset
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Resume:
    """What a fresh session started by a reset takes back."""

    #: The session the reset ended.
    previous_session_id: uuid.UUID
    #: The task whose work note holds the handoff.
    task_id: uuid.UUID
    #: The old session held it: the fresh one takes it back.
    retake: bool
    #: The task's work note, when it exists.
    note_id: uuid.UUID | None


def _draw_arm() -> ResetArm:
    # secrets, not random: the assignment must not be predictable from
    # anything the session or its host can see or seed.
    return ResetArm.RESTART if secrets.randbelow(2) else ResetArm.AS_NOW


async def _reset_of(
    session: AsyncSession, previous_id: uuid.UUID, *, in_flight: bool = False
) -> tuple[AgentSessionBoundary, AgentSessionMessage] | None:
    """The boundary whose reset ended ``previous_id``, with its message:
    queued, and the message delivered, or with ``in_flight`` also claimed
    (a relay is carrying it out and has not reported yet)."""
    states = [MessageState.DELIVERED.value]
    if in_flight:
        states.append(MessageState.CLAIMED.value)
    row = (
        await session.execute(
            select(AgentSessionBoundary, AgentSessionMessage)
            .join(AgentSessionMessage, AgentSessionMessage.id == AgentSessionBoundary.message_id)
            .where(
                AgentSessionBoundary.session_id == previous_id,
                AgentSessionBoundary.ended == BoundaryEnd.QUEUED.value,
                AgentSessionMessage.kind == MessageKind.RESET.value,
                AgentSessionMessage.state.in_(states),
            )
            .order_by(AgentSessionBoundary.begun_at.desc())
            .limit(1)
            .with_for_update(of=AgentSessionMessage)
        )
    ).first()
    return (row[0], row[1]) if row is not None else None


async def _work_note(
    session: AsyncSession, *, org_id: uuid.UUID, task_id: uuid.UUID
) -> list[uuid.UUID]:
    """The task's work note: its ``artifact`` note (``notes.get_or_create_work_note``)."""
    return await note_links_svc.notes_for_task(
        session, org_id=org_id, task_id=task_id, kinds=("artifact",)
    )


async def resume_of(session: AsyncSession, row: AgentSession) -> Resume | None:
    """What the session ``row`` takes back from the one it succeeds, or
    None when it succeeds none."""
    if row.succeeds_session_id is None:
        return None
    found = await _reset_of(session, row.succeeds_session_id)
    if found is None:
        return None
    boundary = found[0]
    notes = await _work_note(session, org_id=row.org_id, task_id=boundary.task_id)
    return Resume(
        previous_session_id=row.succeeds_session_id,
        task_id=boundary.task_id,
        retake=boundary.held,
        note_id=notes[0] if notes else None,
    )


async def open_session(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    agent: SessionAgent,
    host_ref: str,
    project: str | None = None,
    machine: str | None = None,
    title: str | None = None,
    join_key: str | None = None,
    accepts_messages: bool = False,
    succeeds: uuid.UUID | None = None,
) -> tuple[AgentSession, str, Resume | None]:
    """``agent_sessions.open_session``, with the experiment's arm drawn for a
    new session in a project its opener authorized, and, with ``succeeds``,
    the session as the successor of one a reset ended.

    A successor is accepted only for a session this credential opened, whose
    reset is being carried out (claimed by its relay) or was delivered, and
    that has no successor yet; it inherits arm ``B``, because the chain is
    the unit that was assigned. The successor opening is what the reset was
    for, so accepting it is what delivers the reset: the message is marked
    delivered, and the previous session is closed and what its agents held
    freed, as a person's close does (``close_on_request``, asked by the
    rule). The previous session's ``SessionEnd`` for the ``/clear`` usually
    closed it already; its workers and their leases are closed here either
    way. A reset its relay reported failed accepts no successor. Anything
    else is refused, never opened as an ordinary session that silently takes
    back nothing: the host learns its succession was not recognised."""
    new_arm: ResetArm | None = None
    if succeeds is not None:
        caller = await caller_svc.current(session)
        previous = (
            await session.execute(
                select(AgentSession)
                .where(
                    AgentSession.id == succeeds,
                    AgentSession.org_id == org_id,
                    AgentSession.opened_by_user_id == actor_id,
                    AgentSession.opened_by_token_id == caller.token_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        taken = (
            await session.execute(
                select(AgentSession.id).where(AgentSession.succeeds_session_id == succeeds)
            )
        ).first()
        reset = await _reset_of(session, succeeds, in_flight=True)
        if previous is None or taken is not None or reset is None:
            raise UnprocessableError(MessageCode.SESSION_SUCCESSION_INVALID)
        if reset[1].state == MessageState.CLAIMED.value and not await _authorized(
            session, previous
        ):
            # Revoked while the reset was being carried out: revoking stops
            # every reset not yet carried out (section 1), and accepting the
            # successor is what carries it out.
            raise UnprocessableError(MessageCode.SESSION_SUCCESSION_INVALID)
        message = reset[1]
        if message.state == MessageState.CLAIMED.value:
            message.state = MessageState.DELIVERED.value
            message.failure = None
            message.state_since = _now()
            await session.flush()
            await sessions_svc.close_on_request(
                session,
                org_id=org_id,
                session_id=previous.id,
                person_id=message.author_user_id,
                asked_by="rule",
            )
        new_arm = ResetArm.RESTART
    elif project:
        authorized = (
            await session.execute(
                select(SessionResetProject.id).where(
                    SessionResetProject.org_id == org_id,
                    SessionResetProject.user_id == actor_id,
                    SessionResetProject.project == project.strip()[:MAX_PROJECT_CHARS],
                )
            )
        ).first()
        if authorized is not None:
            new_arm = _draw_arm()
    row, key = await sessions_svc.open_session(
        session,
        org_id=org_id,
        actor_id=actor_id,
        agent=agent,
        host_ref=host_ref,
        project=project,
        machine=machine,
        title=title,
        join_key=join_key,
        accepts_messages=accepts_messages,
        new_arm=new_arm,
        succeeds_session_id=succeeds,
    )
    if succeeds is not None and row.succeeds_session_id != succeeds:
        # The host reused an id it had already opened: the row existed, and
        # what it succeeds is fixed at its creation.
        raise UnprocessableError(MessageCode.SESSION_SUCCESSION_INVALID)
    return row, key, await resume_of(session, row)


# ---------------------------------------------------------------------------
# The step at the end of a turn
# ---------------------------------------------------------------------------

#: What the hook does next. ``write_handoff``: block the end of the turn
#: with the instruction. ``reset_queued``: let the turn end; the relay
#: carries the reset out. ``none``: let the turn end; ``reason`` says why.
StepAction = Literal["none", "write_handoff", "reset_queued"]

#: Why nothing was done, in words a log reads.
StepReason = Literal[
    "not_in_experiment",
    "arm_a",
    "not_authorized",
    "failure",
    "no_turn",
    "no_boundary",
    "no_task",
    "several_tasks",
    "no_handoff",
]


@dataclass(frozen=True, slots=True)
class Step:
    action: StepAction
    reason: StepReason | None = None
    task_id: uuid.UUID | None = None
    held: bool = False
    note_id: uuid.UUID | None = None
    cause: BoundaryCause | None = None


async def _workers(session: AsyncSession, session_id: uuid.UUID) -> list[uuid.UUID]:
    return list(
        (await session.execute(select(AgentWorker.id).where(AgentWorker.session_id == session_id)))
        .scalars()
        .all()
    )


async def _turn_started(session: AsyncSession, session_id: uuid.UUID) -> dt.datetime | None:
    return (
        await session.execute(
            select(AgentSessionExchange.turn_started_at).where(
                AgentSessionExchange.session_id == session_id
            )
        )
    ).scalar_one_or_none()


async def _held(
    session: AsyncSession, workers: list[uuid.UUID], at: dt.datetime
) -> list[uuid.UUID]:
    if not workers:
        return []
    return list(
        (
            await session.execute(
                select(TaskLease.task_id).where(
                    TaskLease.holder_worker_id.in_(workers),
                    TaskLease.released_at.is_(None),
                    TaskLease.expires_at > at,
                )
            )
        )
        .scalars()
        .all()
    )


async def _delivered(
    session: AsyncSession, workers: list[uuid.UUID], since: dt.datetime
) -> uuid.UUID | None:
    """The task a worker of the session last moved, since ``since``, into a
    state that checks work or ends it: the turn delivered it."""
    if not workers:
        return None
    return (
        await session.execute(
            select(TaskMove.task_id)
            .join(WorkflowState, WorkflowState.id == TaskMove.into_state_id)
            .where(
                TaskMove.worker_id.in_(workers),
                TaskMove.moved_at >= since,
                or_(WorkflowState.checks_work.is_(True), WorkflowState.is_terminal.is_(True)),
            )
            .order_by(TaskMove.moved_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _open_boundary(
    session: AsyncSession, session_id: uuid.UUID
) -> AgentSessionBoundary | None:
    return (
        await session.execute(
            select(AgentSessionBoundary)
            .where(
                AgentSessionBoundary.session_id == session_id,
                AgentSessionBoundary.ended.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()


def _end(boundary: AgentSessionBoundary, how: BoundaryEnd, at: dt.datetime) -> None:
    boundary.ended = how.value
    boundary.ended_at = at


async def handoff_written(
    session: AsyncSession, *, row: AgentSession, boundary: AgentSessionBoundary
) -> bool:
    """A worker of the session wrote on the task's work note after the
    boundary opened. Read from what the database stamped on the write
    (docs/adr/0115), never from what the session says it wrote."""
    notes = set(await _work_note(session, org_id=row.org_id, task_id=boundary.task_id))
    if not notes:
        return False
    writes = await attribution.writes_by_workers(
        session, await _workers(session, row.id), boundary.begun_at
    )
    return any(w.kind is attribution.WrittenKind.note and w.entity_id in notes for w in writes)


async def _pending_reset(session: AsyncSession, session_id: uuid.UUID) -> bool:
    return (
        await session.execute(
            select(AgentSessionMessage.id).where(
                AgentSessionMessage.session_id == session_id,
                AgentSessionMessage.kind == MessageKind.RESET.value,
                AgentSessionMessage.state.in_(
                    [MessageState.QUEUED.value, MessageState.CLAIMED.value]
                ),
            )
        )
    ).first() is not None


async def step(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    session_id: uuid.UUID,
    head_moved: bool,
    failed: bool,
) -> Step:
    """What the end of this turn means for the rule (docs/adr/0119 sections
    3 and 4). Made by the hook with the credential that opened the session.

    With no boundary open, a clean turn that moved ``HEAD`` or delivered a
    task opens one, for the task the session holds or else the one it
    delivered, and the answer asks for the handoff. With one open, the reset
    is queued once a worker of the session has written on that task's work
    note since the boundary opened. A failure ends the boundary; so does a
    turn begun after it, which is the person, or the session, going on."""
    row = await sessions_svc.own_open(
        session, org_id=org_id, actor_id=actor_id, session_id=session_id
    )
    if row.reset_arm is None:
        return Step("none", "not_in_experiment")
    if row.reset_arm != ResetArm.RESTART.value:
        return Step("none", "arm_a")
    if not await _authorized(session, row):
        return Step("none", "not_authorized")
    if await _pending_reset(session, row.id):
        return Step("reset_queued")
    at = _now()
    boundary = await _open_boundary(session, row.id)
    turn_started = await _turn_started(session, row.id)
    if boundary is not None and turn_started is not None and turn_started > boundary.begun_at:
        _end(boundary, BoundaryEnd.LAPSED, at)
        boundary = None
    if failed:
        if boundary is not None:
            _end(boundary, BoundaryEnd.FAILED, at)
        await session.flush()
        return Step("none", "failure")

    if boundary is not None:
        found = Step(
            "none",
            "no_handoff",
            task_id=boundary.task_id,
            held=boundary.held,
            cause=BoundaryCause(boundary.cause),
        )
        if not await handoff_written(session, row=row, boundary=boundary):
            await session.flush()
            return found
        message = AgentSessionMessage(
            org_id=org_id,
            session_id=row.id,
            author_user_id=row.opened_by_user_id,
            kind=MessageKind.RESET.value,
            body="",
            state=MessageState.QUEUED.value,
            state_since=at,
        )
        session.add(message)
        await session.flush()
        _end(boundary, BoundaryEnd.QUEUED, at)
        boundary.message_id = message.id
        await session.flush()
        await audit.log(
            session,
            org_id=org_id,
            actor_id=row.opened_by_user_id,
            entity="agent_session_message",
            entity_id=message.id,
            action="request_reset",
            diff={
                "session_id": str(row.id),
                "task_id": str(boundary.task_id),
                "asked_by": "rule",
            },
        )
        return Step(
            "reset_queued",
            task_id=boundary.task_id,
            held=boundary.held,
            cause=BoundaryCause(boundary.cause),
        )

    if turn_started is None:
        await session.flush()
        return Step("none", "no_turn")
    workers = await _workers(session, row.id)
    delivered = await _delivered(session, workers, turn_started)
    if head_moved:
        cause = BoundaryCause.HEAD_MOVED
    elif delivered is not None:
        cause = BoundaryCause.TASK_DELIVERED
    else:
        await session.flush()
        return Step("none", "no_boundary")
    held = await _held(session, workers, at)
    if len(held) > 1:
        # Which task's note carries the handoff, and which one the fresh
        # session takes back, would be a guess.
        await session.flush()
        return Step("none", "several_tasks")
    task_id, is_held = (held[0], True) if held else (delivered, False)
    if task_id is None:
        await session.flush()
        return Step("none", "no_task")
    boundary = AgentSessionBoundary(
        org_id=org_id,
        session_id=row.id,
        task_id=task_id,
        held=is_held,
        cause=cause.value,
        begun_at=at,
    )
    session.add(boundary)
    await session.flush()
    notes = await _work_note(session, org_id=org_id, task_id=task_id)
    return Step(
        "write_handoff",
        task_id=task_id,
        held=is_held,
        note_id=notes[0] if notes else None,
        cause=cause,
    )


# ---------------------------------------------------------------------------
# The relay's claim
# ---------------------------------------------------------------------------


async def claimable(session: AsyncSession, message: AgentSessionMessage) -> str | None:
    """Why a queued reset must not be handed to the relay any more, or None.

    Read at the claim, not only when it was queued: the person may have
    revoked the project since, or the session may have started a turn,
    which a reset would cut off."""
    row = (
        await session.execute(select(AgentSession).where(AgentSession.id == message.session_id))
    ).scalar_one()
    if row.reset_arm != ResetArm.RESTART.value or not await _authorized(session, row):
        return "the project is no longer authorized for resets"
    began = await _turn_started(session, row.id)
    if began is not None and began > message.created_at:
        return "a turn began after the reset was queued"
    return None


async def purge_closed(session: AsyncSession, *, before: dt.datetime) -> None:
    """Delete the boundaries of sessions closed before ``before``, with
    their messages (``session_messages.purge_closed``)."""
    await session.execute(
        delete(AgentSessionBoundary)
        .where(
            exists().where(
                and_(
                    AgentSession.id == AgentSessionBoundary.session_id,
                    AgentSession.closed_at < before,
                )
            )
        )
        .execution_options(synchronize_session=False)
    )
