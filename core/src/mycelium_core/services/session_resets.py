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
- :func:`decide` is the ``Stop`` hook's, with the credential that opened the
  session, at the end of a turn, and answers synchronously: open a boundary
  and ask for the handoff, or, the handoff found, reset, recorded against
  that turn. Everything the server can check, it checks here: the
  authorization, the arm, the turn, the task, the handoff. What only the
  machine knows (whether ``HEAD`` moved, whether a tool failed) is the
  hook's word, and the worst a false word can cause is the reset the rule
  would have caused for a session that has written its handoff. A reset
  hands the hook a single-use token for the launcher's order.
- :func:`redeem` is the launcher's, right before it types ``/clear``: it
  succeeds once, for the session and turn the reset was decided at, with
  the token the decision handed out, while the project is still authorized
  and the session has not gone on. The launcher's socket is reachable by
  every process of the person, the session's own model included; what
  makes an order sent there harmless is that nothing is typed on one the
  server does not redeem.
- :func:`resume_of` is read by the opening of the fresh session.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import secrets
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import and_, delete, exists, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from agent_harness_adapters.vocabulary import HostCapability
from mycelium_core.errors import ForbiddenError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_session import (
    AgentSession,
    ResetArm,
    SessionReporter,
    SessionStart,
)
from mycelium_core.models.agent_session_exchange import AgentSessionExchange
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
    """Stop the rule in ``project``. A reset already decided and not yet
    carried out is refused when its launcher redeems the order
    (:func:`redeem`) and when its successor asks to be accepted
    (:func:`open_session`)."""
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


async def _reset_of(session: AsyncSession, previous_id: uuid.UUID) -> AgentSessionBoundary | None:
    """The last boundary of ``previous_id`` that ended in a reset."""
    return (
        await session.execute(
            select(AgentSessionBoundary)
            .where(
                AgentSessionBoundary.session_id == previous_id,
                AgentSessionBoundary.ended == BoundaryEnd.RESET.value,
            )
            .order_by(AgentSessionBoundary.ended_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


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
    boundary = await _reset_of(session, row.succeeds_session_id)
    if boundary is None:
        return None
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
    agent: str,
    agent_name: str | None = None,
    capabilities: Iterable[HostCapability] | None = None,
    reported_by: SessionReporter = SessionReporter.HOOKS,
    host_ref: str,
    project: str | None = None,
    machine: str | None = None,
    title: str | None = None,
    model: str | None = None,
    join_key: str | None = None,
    accepts_messages: bool = False,
    succeeds: uuid.UUID | None = None,
    succeeds_prompt: str | None = None,
    start: SessionStart | None = None,
    person_prompts_reported: bool = False,
) -> tuple[AgentSession, str, Resume | None]:
    """``agent_sessions.open_session``, with the experiment's arm drawn for a
    new session in a project its opener authorized, and, with ``succeeds``
    and ``succeeds_prompt``, the session as the successor of one a reset
    ended. A session the orchestrator reports draws no arm: the rule acts at
    the end of a turn through the host's hooks, which are silent in it
    (docs/adr/0121, amendment of 2026-12-22).

    A successor is accepted only for a session this credential opened, whose
    last reset was decided at the end of the turn ``succeeds_prompt``, that
    has begun no turn since (a session that went on was not cleared for that
    reset), whose project its person still authorizes (revoking stops every
    reset not yet carried out), and that has no successor yet; it inherits
    arm ``B``, because the chain is the unit that was assigned. Accepting it
    is what carries the reset out: the previous session is closed and what
    its agents held freed, as a person's close does (``close_on_request``,
    asked by the rule). The previous session's ``SessionEnd`` for the
    ``/clear`` usually closed it already; its workers and their leases are
    closed here either way. Anything else is refused, never opened as an
    ordinary session that silently takes back nothing: the host learns its
    succession was not recognised."""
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
        reset = await _reset_of(session, succeeds) if previous is not None else None
        if (
            # The successor is restarted by its host's hooks, in arm B. The
            # orchestrator's session has neither (docs/adr/0121).
            reported_by is not SessionReporter.HOOKS
            or previous is None
            or taken is not None
            or reset is None
            or reset.prompt_id != succeeds_prompt
            or not await _authorized(session, previous)
            or _went_on(await _turn_started(session, succeeds), reset)
        ):
            raise UnprocessableError(MessageCode.SESSION_SUCCESSION_INVALID)
        await sessions_svc.close_on_request(
            session,
            org_id=org_id,
            session_id=previous.id,
            person_id=previous.opened_by_user_id,
            asked_by="rule",
        )
        new_arm = ResetArm.RESTART
    elif project and reported_by is SessionReporter.HOOKS:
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
        agent_name=agent_name,
        capabilities=capabilities,
        reported_by=reported_by,
        host_ref=host_ref,
        project=project,
        machine=machine,
        title=title,
        model=model,
        join_key=join_key,
        accepts_messages=accepts_messages,
        new_arm=new_arm,
        succeeds_session_id=succeeds,
        start=start,
        person_prompts_reported=person_prompts_reported,
    )
    if succeeds is not None and row.succeeds_session_id != succeeds:
        # The host reused an id it had already opened: the row existed, and
        # what it succeeds is fixed at its creation.
        raise UnprocessableError(MessageCode.SESSION_SUCCESSION_INVALID)
    return row, key, await resume_of(session, row)


# ---------------------------------------------------------------------------
# The decision at the end of a turn
# ---------------------------------------------------------------------------

#: What the hook does next. ``write_handoff``: block the end of the turn
#: with the instruction. ``reset``: let the turn end, and order the
#: session's launcher to type ``/clear`` once it has. ``none``: let the turn
#: end; ``reason`` says why.
DecisionAction = Literal["none", "write_handoff", "reset"]

#: Why nothing was done, in words a log reads.
DecisionReason = Literal[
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
class Decision:
    action: DecisionAction
    reason: DecisionReason | None = None
    task_id: uuid.UUID | None = None
    held: bool = False
    note_id: uuid.UUID | None = None
    cause: BoundaryCause | None = None
    #: For a reset just decided: the single-use token the launcher redeems
    #: before typing ``/clear``. None when the same turn is asked again: the
    #: token was handed out once, and only its hash is kept.
    order_token: str | None = None


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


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


def _went_on(turn_started: dt.datetime | None, reset: AgentSessionBoundary) -> bool:
    """A turn of the session began after its reset was decided: the
    conversation the reset was for went on, and was not cleared for it."""
    return turn_started is not None and reset.ended_at is not None and turn_started > reset.ended_at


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


async def decide(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    session_id: uuid.UUID,
    prompt_id: str,
    head_moved: bool,
    failed: bool,
    turn_started: dt.datetime | None = None,
) -> Decision:
    """What the end of the turn ``prompt_id`` means for the rule
    (docs/adr/0119 sections 3 to 5). Asked by the ``Stop`` hook with the
    credential that opened the session, and answered before the turn ends.

    With no boundary open, a clean turn that moved ``HEAD`` or delivered a
    task opens one, for the task the session holds or else the one it
    delivered, and the answer asks for the handoff. With one open, a worker
    of the session having written on that task's work note since the
    boundary opened, the answer is a reset: the boundary ends in it, naming
    ``prompt_id``, which is what the successor is later accepted against,
    with ``turn_started`` (when the turn began, read by the hook from the
    transcript; the server's own record of the turn when it names none) and
    the hash of the single-use token the answer carries for the launcher.
    Asked again for the same turn, the answer is the same with no token, and
    nothing more is recorded. A failure ends the boundary; so does a turn begun after it,
    which is the person, or the session, going on."""
    row = await sessions_svc.own_open(
        session, org_id=org_id, actor_id=actor_id, session_id=session_id
    )
    if row.reset_arm is None:
        return Decision("none", "not_in_experiment")
    if row.reset_arm != ResetArm.RESTART.value:
        return Decision("none", "arm_a")
    if not await _authorized(session, row):
        return Decision("none", "not_authorized")
    decided = (
        await session.execute(
            select(AgentSessionBoundary).where(
                AgentSessionBoundary.session_id == row.id,
                AgentSessionBoundary.prompt_id == prompt_id,
            )
        )
    ).scalar_one_or_none()
    if decided is not None:
        return Decision(
            "reset", task_id=decided.task_id, held=decided.held, cause=BoundaryCause(decided.cause)
        )
    at = _now()
    boundary = await _open_boundary(session, row.id)
    turn_started_at = await _turn_started(session, row.id)
    if boundary is not None and turn_started_at is not None and turn_started_at > boundary.begun_at:
        _end(boundary, BoundaryEnd.LAPSED, at)
        boundary = None
    if failed:
        if boundary is not None:
            _end(boundary, BoundaryEnd.FAILED, at)
        await session.flush()
        return Decision("none", "failure")

    if boundary is not None:
        found = Decision(
            "none",
            "no_handoff",
            task_id=boundary.task_id,
            held=boundary.held,
            cause=BoundaryCause(boundary.cause),
        )
        if not await handoff_written(session, row=row, boundary=boundary):
            await session.flush()
            return found
        token = secrets.token_urlsafe(32)
        _end(boundary, BoundaryEnd.RESET, at)
        boundary.prompt_id = prompt_id
        boundary.order_token_hash = _token_hash(token)
        boundary.turn_started_at = turn_started or turn_started_at or boundary.begun_at
        await session.flush()
        await audit.log(
            session,
            org_id=org_id,
            actor_id=row.opened_by_user_id,
            entity="agent_session_boundary",
            entity_id=boundary.id,
            action="decide_reset",
            diff={
                "session_id": str(row.id),
                "task_id": str(boundary.task_id),
                "prompt_id": prompt_id,
                "asked_by": "rule",
            },
        )
        return Decision(
            "reset",
            task_id=boundary.task_id,
            held=boundary.held,
            cause=BoundaryCause(boundary.cause),
            order_token=token,
        )

    if turn_started_at is None:
        await session.flush()
        return Decision("none", "no_turn")
    workers = await _workers(session, row.id)
    delivered = await _delivered(session, workers, turn_started_at)
    if head_moved:
        cause = BoundaryCause.HEAD_MOVED
    elif delivered is not None:
        cause = BoundaryCause.TASK_DELIVERED
    else:
        await session.flush()
        return Decision("none", "no_boundary")
    held = await _held(session, workers, at)
    if len(held) > 1:
        # Which task's note carries the handoff, and which one the fresh
        # session takes back, would be a guess.
        await session.flush()
        return Decision("none", "several_tasks")
    task_id, is_held = (held[0], True) if held else (delivered, False)
    if task_id is None:
        await session.flush()
        return Decision("none", "no_task")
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
    return Decision(
        "write_handoff",
        task_id=task_id,
        held=is_held,
        note_id=notes[0] if notes else None,
        cause=cause,
    )


@dataclass(frozen=True, slots=True)
class Redeemed:
    """What the launcher checks before typing: which conversation the
    reset is for (the host's session id), and when its turn began."""

    host_ref: str
    turn_started: dt.datetime


async def redeem(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    session_id: uuid.UUID,
    prompt_id: str,
    token: str,
) -> Redeemed:
    """Carry out a decided reset's order, once (docs/adr/0119 section 5).

    Succeeds only for an open session this credential opened, whose reset
    was decided at the end of the turn ``prompt_id`` with ``token``, whose
    order has not been redeemed, whose project its person still authorizes,
    and which has begun no turn since. The redemption is recorded in the
    same statement that checks it was not (``redeemed_at``), so two
    redemptions of one order, however close, are one success and one
    refusal. Anything else is refused, and the launcher types nothing."""
    row = await sessions_svc.own_open(
        session, org_id=org_id, actor_id=actor_id, session_id=session_id
    )
    refused = UnprocessableError(MessageCode.SESSION_RESET_NOT_REDEEMABLE)
    reset = (
        await session.execute(
            select(AgentSessionBoundary).where(
                AgentSessionBoundary.session_id == row.id,
                AgentSessionBoundary.prompt_id == prompt_id,
                AgentSessionBoundary.ended == BoundaryEnd.RESET.value,
            )
        )
    ).scalar_one_or_none()
    if (
        reset is None
        or reset.order_token_hash is None
        or reset.turn_started_at is None
        or not hmac.compare_digest(reset.order_token_hash, _token_hash(token))
        or not await _authorized(session, row)
        or _went_on(await _turn_started(session, row.id), reset)
    ):
        raise refused
    at = _now()
    taken = (
        await session.execute(
            update(AgentSessionBoundary)
            .where(
                AgentSessionBoundary.id == reset.id,
                AgentSessionBoundary.redeemed_at.is_(None),
            )
            .values(redeemed_at=at)
            .returning(AgentSessionBoundary.id)
            .execution_options(synchronize_session=False)
        )
    ).first()
    if taken is None:
        raise refused
    await audit.log(
        session,
        org_id=org_id,
        actor_id=row.opened_by_user_id,
        entity="agent_session_boundary",
        entity_id=reset.id,
        action="redeem_reset",
        diff={"session_id": str(row.id), "prompt_id": prompt_id},
    )
    return Redeemed(host_ref=row.host_ref, turn_started=reset.turn_started_at)


async def purge_closed(session: AsyncSession, *, before: dt.datetime) -> None:
    """Delete the boundaries of sessions closed before ``before``, when
    their messages go (``session_messages.purge_closed``)."""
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
