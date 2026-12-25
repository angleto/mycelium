"""Register a machine, order it to start an agent, and stop what it runs
(docs/adr/0121, amendment of 2026-12-22).

Who may do what is the point of this module:

- :func:`write`, :func:`withdraw`, :func:`stop`, :func:`forget` and
  :func:`instruction` are a person's, on their own machines and orders. The
  CLI's token is refused: any agent on the machine can run the CLI, and one
  that could write an order could start others in every allowed project.
- :func:`register`, :func:`poll` and :func:`report` are the orchestrator's,
  with the credential that registered the machine and no other.
- :func:`machines` and :func:`orders` are read by the workspace, and never
  carry an instruction.

**At most once.** A claim moves an order to ``claimed`` under the machine's
row lock and the order's, in one statement's predicate, and nothing moves it
back. A stop is the opposite: ending a session twice does nothing more, and
one that is lost leaves an agent running, so :func:`poll` hands a stop out
again until its outcome is reported.

**The times**, measured on 2026-12-22 on the machine the relays of this
project run on. A relay asks every 5 s and gives a call up to 4 s. In its log
of 2.1 days, 245 failed calls make 14 outages: 12 of at most 22 s, one of
54 s, one of 213 s, nearly all a name that did not resolve.

- :data:`NOT_HEARD_AFTER`, 60 s: 13 of the 14 outages would not have made a
  live machine look switched off. Longer would accept orders for one that is.
- :data:`EXPIRES_AFTER`, 5 min: over the longest outage, so an order written
  just before it still starts, and short enough that its person is there. It
  also bounds the wait for a free seat.
- :data:`UNCERTAIN_AFTER`, 2 min: a working copy of this repository took
  0.5 s, so a start that has said nothing for two minutes is not the normal
  case. It decides only what is shown: a report that comes later, after an
  outage of 213 s, is still recorded.

What this does not cover:

- A machine that signs in again has a new credential and registers a new row;
  the old row stops being heard, and a stop waiting for it is never handed
  out.
- :func:`purge` deletes the order. An order a model proposed also stays in
  the request the person answered (``decision_requests``), which the database
  neither rewrites nor deletes (docs/adr/0122): read by that person alone.
"""

from __future__ import annotations

import datetime as dt
import enum
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from sqlalchemy import and_, delete, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from agent_harness_adapters.vocabulary import HostCapability
from mycelium_core.errors import ForbiddenError, NotFoundError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_order import (
    MAX_INSTRUCTION_CHARS,
    REFUSALS,
    AgentMachine,
    AgentOrder,
    OrderReason,
    OrderState,
    PermissionMode,
)
from mycelium_core.models.agent_session import (
    MAX_SERVICE_NAME_CHARS,
    SERVICE_KEY_PATTERN,
    AgentSession,
    SessionCloseReason,
    SessionReporter,
)
from mycelium_core.models.agent_session_message import (
    AgentSessionMessage,
    DrivenFailure,
    MessageKind,
    MessageState,
)
from mycelium_core.models.membership import Role
from mycelium_core.models.task import Task
from mycelium_core.services import audit
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import session_messages as messages_svc
from mycelium_core.services.rbac import require_role

NOT_HEARD_AFTER = dt.timedelta(seconds=60)
EXPIRES_AFTER = dt.timedelta(minutes=5)
UNCERTAIN_AFTER = dt.timedelta(minutes=2)

#: How far back :func:`stops` looks: a stop asked on a Friday for a machine
#: switched off is still on the page after a week away.
STOPS_SHOWN_FOR = dt.timedelta(days=14)


class OrderStatus(enum.StrEnum):
    """What a person reads: the states stored, and two the time decides."""

    QUEUED = "queued"
    CLAIMED = "claimed"
    STARTED = "started"
    REFUSED = "refused"
    FAILED = "failed"
    WITHDRAWN = "withdrawn"
    #: Queued for longer than :data:`EXPIRES_AFTER`. Never taken.
    EXPIRED = "expired"
    #: Taken and not reported for :data:`UNCERTAIN_AFTER`: it may have
    #: started. Never started again on its own.
    UNCERTAIN = "uncertain"


# ---------------------------------------------------------------------------
# What a machine offers
# ---------------------------------------------------------------------------


def _printable(value: str) -> str:
    if not value.isprintable() or value != value.strip():
        raise ValueError("printable characters only, with no space around them")
    return value


def no_folder(value: str) -> str:
    """No slash of either kind: a name with one is refused whether or not it
    is a folder, since ``x/home/ada`` cannot be told from one."""
    if re.search(r"[/\\]|^([~$%]|[A-Za-z]:)|^\.{1,2}$", value):
        raise ValueError("a name, not the path of a folder")
    return value


def _model_name(value: str) -> str:
    """``model`` or ``provider/model``. A service whose own ids are longer
    (``accounts/x/models/y``) has its driver register a short name for each:
    a third part reads the same as a folder."""
    parts = value.split("/")
    if len(parts) > 2 or parts[0].endswith(":"):
        raise ValueError("a model, or provider/model")
    for part in parts:
        no_folder(part or ".")
    return value


#: What a machine, a project or a service is called.
PlainName = Annotated[
    str,
    Field(min_length=1, max_length=128),
    AfterValidator(_printable),
    AfterValidator(no_folder),
]
ModelName = Annotated[
    str,
    Field(min_length=1, max_length=128),
    AfterValidator(_printable),
    AfterValidator(_model_name),
]


class AgentService(BaseModel):
    """One service a machine can run, as its driver declares it."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(pattern=SERVICE_KEY_PATTERN)
    name: PlainName = Field(max_length=MAX_SERVICE_NAME_CHARS)
    models: list[ModelName] = Field(
        default_factory=list,
        max_length=64,
        description="The models an order may name. Empty: only the service's own default.",
    )
    modes: list[PermissionMode] = Field(
        min_length=1,
        description="The permission modes its driver can honour, within the machine's ceiling.",
    )
    capabilities: list[HostCapability] = Field(
        default_factory=list, description="What it can do, complete: one not named is missing."
    )


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MachineView:
    id: uuid.UUID
    name: str
    mine: bool
    heard: bool
    heard_at: dt.datetime
    seats: int
    projects: list[str]
    services: list[AgentService]


@dataclass(frozen=True, slots=True)
class OrderView:
    """An order as anybody in the workspace reads it: no instruction."""

    id: uuid.UUID
    machine_id: uuid.UUID
    machine: str
    mine: bool
    project: str
    task_id: uuid.UUID | None
    service: str
    service_name: str | None
    model: str | None
    mode: PermissionMode
    worktree: bool
    status: OrderStatus
    status_since: dt.datetime
    created_at: dt.datetime
    reason: OrderReason | None
    stop_asked: bool
    session_id: uuid.UUID | None


@dataclass(frozen=True, slots=True)
class ClaimedOrder:
    """What the machine that takes an order is given, once."""

    id: uuid.UUID
    project: str
    task_id: uuid.UUID | None
    instruction: str | None
    service: str
    model: str | None
    mode: PermissionMode
    worktree: bool


@dataclass(frozen=True, slots=True)
class PendingStop:
    message_id: uuid.UUID
    session_id: uuid.UUID
    #: The service's own id of the session.
    host_ref: str
    service: str


@dataclass(frozen=True, slots=True)
class StopView:
    session_id: uuid.UUID
    title: str | None
    project: str | None
    machine: str | None
    #: None: nothing on its machine can end it, so nothing was asked.
    status: messages_svc.Status | None
    status_since: dt.datetime | None
    #: An orchestrator's. A relay's own words are on the session's messages,
    #: which only the person reads: they may name a folder.
    failure: DrivenFailure | None


@dataclass(frozen=True, slots=True)
class Stopped:
    sessions: list[StopView]
    #: The orders that will not start, and the ones being started, whose
    #: session is asked to end as soon as it is reported.
    withdrawn: list[uuid.UUID]
    stopping: list[uuid.UUID]


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _heard(m: AgentMachine, at: dt.datetime) -> bool:
    return at - m.heard_at <= NOT_HEARD_AFTER


def status_of(o: AgentOrder, at: dt.datetime) -> OrderStatus:
    if o.state == OrderState.QUEUED.value and at - o.state_since > EXPIRES_AFTER:
        return OrderStatus.EXPIRED
    if o.state == OrderState.CLAIMED.value and at - o.state_since > UNCERTAIN_AFTER:
        return OrderStatus.UNCERTAIN
    return OrderStatus(o.state)


def _services(m: AgentMachine) -> list[AgentService]:
    return [AgentService.model_validate(s) for s in m.services]


def _machine_view(m: AgentMachine, actor_id: uuid.UUID, at: dt.datetime) -> MachineView:
    return MachineView(
        id=m.id,
        name=m.name,
        mine=m.user_id == actor_id,
        heard=_heard(m, at),
        heard_at=m.heard_at,
        seats=m.seats,
        projects=list(m.projects),
        services=_services(m),
    )


def _order_view(o: AgentOrder, m: AgentMachine, actor_id: uuid.UUID, at: dt.datetime) -> OrderView:
    return OrderView(
        id=o.id,
        machine_id=m.id,
        machine=m.name,
        mine=o.author_user_id == actor_id,
        project=o.project,
        task_id=o.task_id,
        service=o.service,
        service_name=next((s.name for s in _services(m) if s.key == o.service), None),
        model=o.model,
        mode=PermissionMode(o.mode),
        worktree=o.worktree,
        status=status_of(o, at),
        status_since=o.state_since,
        created_at=o.created_at,
        reason=None if o.reason is None else OrderReason(o.reason),
        stop_asked=o.stop_asked,
        session_id=o.session_id,
    )


# ---------------------------------------------------------------------------
# The machine's side
# ---------------------------------------------------------------------------


async def _token(session: AsyncSession, org_id: uuid.UUID, actor_id: uuid.UUID) -> uuid.UUID:
    token_id = (await caller_svc.current(session)).token_id
    if token_id is None:
        raise ForbiddenError(MessageCode.SESSION_NEEDS_CREDENTIAL)
    await require_role(session, org_id, actor_id, Role.member)
    return token_id


async def register(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    name: str,
    projects: Sequence[str],
    seats: int,
    services: Sequence[AgentService],
) -> MachineView:
    """Say what this machine offers now. The whole of it, every time: what is
    left out is no longer offered."""
    token_id = await _token(session, org_id, actor_id)
    keys = [s.key for s in services]
    if len(set(keys)) != len(keys):
        raise UnprocessableError(MessageCode.AGENT_MACHINE_SERVICE_TWICE)
    at = _now()
    offered = {
        "projects": sorted(set(projects)),
        "seats": seats,
        "services": [s.model_dump(mode="json") for s in services],
    }
    await session.execute(
        insert(AgentMachine)
        .values(
            id=uuid.uuid4(),
            org_id=org_id,
            user_id=actor_id,
            token_id=token_id,
            name=name,
            heard_at=at,
            **offered,
        )
        .on_conflict_do_nothing(constraint="uq_agent_machines_token_name")
    )
    m = (
        await session.execute(
            select(AgentMachine)
            .where(
                AgentMachine.org_id == org_id,
                AgentMachine.token_id == token_id,
                AgentMachine.name == name,
            )
            .with_for_update()
        )
    ).scalar_one()
    if any(getattr(m, field) != value for field, value in offered.items()):
        for field, value in offered.items():
            setattr(m, field, value)
        m.version += 1
    m.heard_at = at
    await session.flush()
    return _machine_view(m, actor_id, at)


async def _own_machine(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, machine_id: uuid.UUID
) -> AgentMachine:
    """The machine this credential registered, locked: two polls of one
    machine take different orders, or none."""
    token_id = await _token(session, org_id, actor_id)
    m = (
        await session.execute(
            select(AgentMachine)
            .where(
                AgentMachine.id == machine_id,
                AgentMachine.org_id == org_id,
                AgentMachine.user_id == actor_id,
                AgentMachine.token_id == token_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if m is None:
        raise NotFoundError(MessageCode.AGENT_MACHINE_NOT_FOUND)
    return m


async def poll(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    machine_id: uuid.UUID,
    free_seats: int,
) -> tuple[list[PendingStop], ClaimedOrder | None]:
    """Say the machine is there, and take what waits for it: the stops, all
    of them, and an order only when there is none and a seat is free."""
    m = await _own_machine(session, org_id=org_id, actor_id=actor_id, machine_id=machine_id)
    at = _now()
    m.heard_at = at
    await session.flush()
    waiting = await _take_stops(session, m, at)
    if waiting or free_seats < 1:
        return waiting, None
    order = (
        await session.execute(
            select(AgentOrder)
            .where(
                AgentOrder.machine_id == m.id,
                AgentOrder.state == OrderState.QUEUED.value,
                AgentOrder.state_since >= at - EXPIRES_AFTER,
            )
            .order_by(AgentOrder.created_at.asc(), AgentOrder.id)
            .limit(1)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if order is None:
        return [], None
    order.state = OrderState.CLAIMED.value
    order.state_since = at
    await session.flush()
    return [], ClaimedOrder(
        id=order.id,
        project=order.project,
        task_id=order.task_id,
        instruction=order.instruction,
        service=order.service,
        model=order.model,
        mode=PermissionMode(order.mode),
        worktree=order.worktree,
    )


async def _take_stops(session: AsyncSession, m: AgentMachine, at: dt.datetime) -> list[PendingStop]:
    """The stops of the sessions this machine drives that nobody has said
    the outcome of, whether or not the session still reads as open: the idle
    sweep closes the row of a machine that was off for days, and its agent
    may be alive."""
    rows = (
        await session.execute(
            select(AgentSessionMessage, AgentSession)
            .join(AgentSession, AgentSession.id == AgentSessionMessage.session_id)
            .where(
                AgentSession.org_id == m.org_id,
                AgentSession.opened_by_token_id == m.token_id,
                AgentSession.machine == m.name,
                AgentSession.reported_by == SessionReporter.ORCHESTRATOR.value,
                AgentSessionMessage.kind == MessageKind.CLOSE.value,
                AgentSessionMessage.state.in_(
                    [MessageState.QUEUED.value, MessageState.CLAIMED.value]
                ),
            )
            .order_by(AgentSessionMessage.created_at.asc(), AgentSessionMessage.id)
            .with_for_update(of=AgentSessionMessage)
        )
    ).all()
    for msg, _ in rows:
        if msg.state == MessageState.QUEUED.value:
            msg.state = MessageState.CLAIMED.value
            msg.state_since = at
    await session.flush()
    return [
        PendingStop(message_id=msg.id, session_id=s.id, host_ref=s.host_ref, service=s.agent)
        for msg, s in rows
    ]


async def report(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    order_id: uuid.UUID,
    outcome: Literal["started", "refused", "failed"],
    session_id: uuid.UUID | None = None,
    reason: OrderReason | None = None,
) -> OrderView:
    """Say what became of an order this machine took. The first answer
    counts, however late; a repeat is answered with what is stored."""
    token_id = await _token(session, org_id, actor_id)
    found = (
        await session.execute(
            select(AgentOrder, AgentMachine)
            .join(AgentMachine, AgentMachine.id == AgentOrder.machine_id)
            .where(
                AgentOrder.id == order_id,
                AgentOrder.org_id == org_id,
                AgentMachine.user_id == actor_id,
                AgentMachine.token_id == token_id,
            )
            .with_for_update(of=AgentOrder)
        )
    ).one_or_none()
    if found is None:
        raise NotFoundError(MessageCode.AGENT_ORDER_NOT_FOUND)
    order, machine = found
    at = _now()
    if order.state == OrderState.CLAIMED.value:
        if outcome == "started":
            if reason is not None:
                raise UnprocessableError(MessageCode.AGENT_ORDER_REPORT_INVALID)
            order.session_id = await _driven_session(
                session, machine, session_id=session_id, service=order.service
            )
        elif (
            session_id is not None
            or reason is None
            or ((reason in REFUSALS) is not (outcome == "refused"))
        ):
            raise UnprocessableError(MessageCode.AGENT_ORDER_REPORT_INVALID)
        order.state = OrderState(outcome).value
        order.state_since = at
        order.reason = None if reason is None else reason.value
        await session.flush()
        if order.stop_asked and order.session_id is not None:
            await messages_svc.queue_close(
                session,
                org_id=org_id,
                session_id=order.session_id,
                author_id=order.author_user_id,
            )
    elif order.state in (OrderState.QUEUED.value, OrderState.WITHDRAWN.value):
        raise UnprocessableError(MessageCode.AGENT_ORDER_NOT_TAKEN)
    return _order_view(order, machine, actor_id, at)


async def _driven_session(
    session: AsyncSession, m: AgentMachine, *, session_id: uuid.UUID | None, service: str
) -> uuid.UUID:
    """The session an order became: one this machine drives, of the service
    the order asked for, that no other order became. Locked, as a stop locks
    it to write a close."""
    found = (
        await session.execute(
            select(AgentSession.id)
            .where(
                AgentSession.id == session_id,
                AgentSession.org_id == m.org_id,
                AgentSession.opened_by_token_id == m.token_id,
                AgentSession.machine == m.name,
                AgentSession.agent == service,
                AgentSession.reported_by == SessionReporter.ORCHESTRATOR.value,
                ~select(AgentOrder.id).where(AgentOrder.session_id == session_id).exists(),
            )
            .with_for_update(key_share=True)
        )
    ).scalar_one_or_none()
    if found is None:
        raise UnprocessableError(MessageCode.AGENT_ORDER_REPORT_INVALID)
    return found


# ---------------------------------------------------------------------------
# The person's side
# ---------------------------------------------------------------------------


async def _persons_machine(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, machine_id: uuid.UUID
) -> AgentMachine:
    m = (
        await session.execute(
            select(AgentMachine).where(
                AgentMachine.id == machine_id,
                AgentMachine.org_id == org_id,
                AgentMachine.user_id == actor_id,
            )
        )
    ).scalar_one_or_none()
    if m is None:
        raise NotFoundError(MessageCode.AGENT_MACHINE_NOT_FOUND)
    return m


@dataclass(frozen=True, slots=True)
class Wanted:
    """An order as its author writes it."""

    machine_id: uuid.UUID
    project: str
    service: str
    mode: PermissionMode
    task_id: uuid.UUID | None = None
    instruction: str | None = None
    model: str | None = None
    worktree: bool = True


async def admit(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, wanted: Wanted
) -> AgentMachine:
    """The machine, if it can be given this order now; else why not. Asked
    when a model proposes the order and again when it is written."""
    m = await _persons_machine(
        session, org_id=org_id, actor_id=actor_id, machine_id=wanted.machine_id
    )
    if wanted.project not in m.projects:
        raise UnprocessableError(MessageCode.AGENT_ORDER_PROJECT, machine=m.name)
    service = next((s for s in _services(m) if s.key == wanted.service), None)
    if service is None:
        raise UnprocessableError(MessageCode.AGENT_ORDER_SERVICE, machine=m.name)
    if wanted.model is not None and wanted.model not in service.models:
        raise UnprocessableError(MessageCode.AGENT_ORDER_MODEL, service=service.name)
    if wanted.mode not in service.modes:
        raise UnprocessableError(MessageCode.AGENT_ORDER_MODE, service=service.name)
    words = (wanted.instruction or "").strip()
    if wanted.task_id is None and not words:
        raise UnprocessableError(MessageCode.AGENT_ORDER_EMPTY)
    if len(words) > MAX_INSTRUCTION_CHARS:
        raise UnprocessableError(MessageCode.AGENT_ORDER_TOO_LONG, max=MAX_INSTRUCTION_CHARS)
    if wanted.task_id is not None:
        known = await session.scalar(
            select(Task.id).where(Task.id == wanted.task_id, Task.org_id == org_id)
        )
        if known is None:
            raise NotFoundError(MessageCode.TASK_NOT_FOUND)
    # Last: the rest is the order's fault, and stays wrong when it is back.
    if not _heard(m, _now()):
        raise UnprocessableError(MessageCode.AGENT_MACHINE_NOT_HEARD, machine=m.name)
    return m


async def write(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, wanted: Wanted
) -> OrderView:
    """Order a machine of the caller's to start an agent."""
    await messages_svc.require_person(session, org_id, actor_id)
    m = await admit(session, org_id=org_id, actor_id=actor_id, wanted=wanted)
    at = _now()
    order = AgentOrder(
        org_id=org_id,
        machine_id=m.id,
        author_user_id=actor_id,
        project=wanted.project,
        task_id=wanted.task_id,
        instruction=(wanted.instruction or "").strip() or None,
        service=wanted.service,
        model=wanted.model,
        mode=wanted.mode.value,
        worktree=wanted.worktree,
        state=OrderState.QUEUED.value,
        state_since=at,
    )
    session.add(order)
    await session.flush()
    await session.refresh(order, ["created_at"])
    # The instruction stays out of the log: it may hold anything.
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="agent_order",
        entity_id=order.id,
        action="write",
        diff={"machine_id": str(m.id), "service": order.service, "mode": order.mode},
    )
    return _order_view(order, m, actor_id, at)


async def withdraw(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, order_id: uuid.UUID
) -> OrderView:
    """Take an order back. Before a machine takes it, it never starts. After,
    it may be starting: the session it becomes is asked to end. Once started,
    it is the session that is stopped."""
    await messages_svc.require_person(session, org_id, actor_id)
    found = (
        await session.execute(
            select(AgentOrder, AgentMachine)
            .join(AgentMachine, AgentMachine.id == AgentOrder.machine_id)
            .where(
                AgentOrder.id == order_id,
                AgentOrder.org_id == org_id,
                AgentOrder.author_user_id == actor_id,
            )
            .with_for_update(of=AgentOrder)
        )
    ).one_or_none()
    if found is None:
        raise NotFoundError(MessageCode.AGENT_ORDER_NOT_FOUND)
    order, machine = found
    at = _now()
    if order.state not in (
        OrderState.QUEUED.value,
        OrderState.CLAIMED.value,
        OrderState.WITHDRAWN.value,
    ):
        raise UnprocessableError(MessageCode.AGENT_ORDER_OVER)
    _take_back(order, at)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="agent_order",
        entity_id=order.id,
        action="withdraw",
        diff={"state": order.state},
    )
    return _order_view(order, machine, actor_id, at)


def _take_back(order: AgentOrder, at: dt.datetime) -> None:
    if order.state == OrderState.QUEUED.value:
        order.state = OrderState.WITHDRAWN.value
        order.state_since = at
    elif order.state == OrderState.CLAIMED.value:
        order.stop_asked = True


async def stop(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    machine_id: uuid.UUID | None,
) -> Stopped:
    """Stop every session of one machine of the caller's, or, with none
    named, every session they opened; and every order that would open one.

    Orders first: one that is reported started while this runs either is
    seen here with its session, or waits for this and finds it is to stop.

    A session is asked through whoever delivers to it: the orchestrator that
    drives it, or its own relay. One with neither is answered as such: the
    person ends it where it runs.

    A driven session the idle sweep closed is asked too: its machine was
    silent for days, which says nothing of its agent. Until a stop has been
    carried out, and for as long as a closed session is kept."""
    await messages_svc.require_person(session, org_id, actor_id)
    mine = [AgentSession.org_id == org_id, AgentSession.opened_by_user_id == actor_id]
    theirs = [
        AgentOrder.org_id == org_id,
        AgentMachine.user_id == actor_id,
        AgentOrder.state.in_([OrderState.QUEUED.value, OrderState.CLAIMED.value]),
    ]
    if machine_id is not None:
        m = await _persons_machine(session, org_id=org_id, actor_id=actor_id, machine_id=machine_id)
        mine += [AgentSession.opened_by_token_id == m.token_id, AgentSession.machine == m.name]
        theirs.append(AgentOrder.machine_id == m.id)
    at = _now()
    orders = (
        (
            await session.execute(
                select(AgentOrder)
                .join(AgentMachine, AgentMachine.id == AgentOrder.machine_id)
                .where(*theirs)
                .order_by(AgentOrder.id)
                .with_for_update(of=AgentOrder)
            )
        )
        .scalars()
        .all()
    )
    for order in orders:
        _take_back(order, at)
    await session.flush()
    maybe_alive = and_(
        AgentSession.closed_reason == SessionCloseReason.IDLE.value,
        AgentSession.reported_by == SessionReporter.ORCHESTRATOR.value,
        AgentSession.closed_at > at - messages_svc.RETAIN_AFTER_CLOSE,
        ~select(AgentSessionMessage.id)
        .where(
            AgentSessionMessage.session_id == AgentSession.id,
            AgentSessionMessage.kind == MessageKind.CLOSE.value,
            AgentSessionMessage.state == MessageState.DELIVERED.value,
            AgentSessionMessage.state_since > AgentSession.closed_at,
        )
        .exists(),
    )
    # The lock ``session_messages`` takes to write one (see ``_own_target``).
    targets = (
        (
            await session.execute(
                select(AgentSession)
                .where(*mine, or_(AgentSession.closed_at.is_(None), maybe_alive))
                .order_by(AgentSession.id)
                .with_for_update(key_share=True)
            )
        )
        .scalars()
        .all()
    )
    views = []
    for s in targets:
        asked = (
            await messages_svc.queue_close(
                session, org_id=org_id, session_id=s.id, author_id=actor_id
            )
            if messages_svc.can_be_closed(s)
            else None
        )
        views.append(_stop_view(s, asked))
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="agent_machine",
        entity_id=machine_id,
        action="stop",
        diff={"sessions": len(views), "orders": len(orders)},
    )
    return Stopped(
        sessions=views,
        withdrawn=[o.id for o in orders if o.state == OrderState.WITHDRAWN.value],
        stopping=[o.id for o in orders if o.stop_asked],
    )


def _stop_view(s: AgentSession, m: messages_svc.MessageView | None) -> StopView:
    return StopView(
        session_id=s.id,
        title=s.title,
        project=s.project,
        machine=s.machine,
        status=None if m is None else m.status,
        status_since=None if m is None else m.status_since,
        failure=DrivenFailure(m.failure)
        if m is not None and m.failure in set(DrivenFailure)
        else None,
    )


async def stops(session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID) -> list[StopView]:
    """What became of the stops the caller asked for, newest first: every one
    not carried out yet, and the others of the last
    :data:`STOPS_SHOWN_FOR`."""
    at = _now()
    rows = (
        await session.execute(
            select(AgentSessionMessage, AgentSession)
            .join(AgentSession, AgentSession.id == AgentSessionMessage.session_id)
            .where(
                AgentSessionMessage.org_id == org_id,
                AgentSessionMessage.author_user_id == actor_id,
                AgentSessionMessage.kind == MessageKind.CLOSE.value,
                or_(
                    AgentSessionMessage.created_at >= at - STOPS_SHOWN_FOR,
                    AgentSessionMessage.state.in_(
                        [MessageState.QUEUED.value, MessageState.CLAIMED.value]
                    ),
                ),
            )
            .order_by(AgentSessionMessage.created_at.desc(), AgentSessionMessage.id)
        )
    ).all()
    return [_stop_view(s, messages_svc.view(m, at)) for m, s in rows]


async def forget(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, machine_id: uuid.UUID
) -> None:
    """Remove a machine and its orders. One that is still there registers
    again when it next starts; its sessions stay."""
    await messages_svc.require_person(session, org_id, actor_id)
    m = await _persons_machine(session, org_id=org_id, actor_id=actor_id, machine_id=machine_id)
    if _heard(m, _now()):
        raise UnprocessableError(MessageCode.AGENT_MACHINE_STILL_HEARD, machine=m.name)
    await session.delete(m)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="agent_machine",
        entity_id=machine_id,
        action="forget",
        diff={},
    )


async def instruction(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, order_id: uuid.UUID
) -> str | None:
    """The instruction of an order, for the person who wrote it."""
    await messages_svc.require_person(session, org_id, actor_id)
    found = (
        await session.execute(
            select(AgentOrder.instruction).where(
                AgentOrder.id == order_id,
                AgentOrder.org_id == org_id,
                AgentOrder.author_user_id == actor_id,
            )
        )
    ).one_or_none()
    if found is None:
        raise NotFoundError(MessageCode.AGENT_ORDER_NOT_FOUND)
    words: str | None = found[0]
    return words


async def machines(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID
) -> list[MachineView]:
    """The machines of the workspace, the caller's first."""
    at = _now()
    rows = (
        (
            await session.execute(
                select(AgentMachine)
                .where(AgentMachine.org_id == org_id)
                .order_by(
                    (AgentMachine.user_id == actor_id).desc(),
                    AgentMachine.heard_at.desc(),
                    AgentMachine.id,
                )
            )
        )
        .scalars()
        .all()
    )
    return [_machine_view(m, actor_id, at) for m in rows]


async def orders(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, limit: int = 50
) -> list[OrderView]:
    """The latest orders of the workspace, newest first, without their
    instruction."""
    at = _now()
    rows = (
        await session.execute(
            select(AgentOrder, AgentMachine)
            .join(AgentMachine, AgentMachine.id == AgentOrder.machine_id)
            .where(AgentOrder.org_id == org_id)
            .order_by(AgentOrder.created_at.desc(), AgentOrder.id)
            .limit(limit)
        )
    ).all()
    return [_order_view(o, m, actor_id, at) for o, m in rows]


async def purge(session: AsyncSession, *, now: dt.datetime | None = None) -> int:
    """Delete the orders whose words are no longer needed, on the term of a
    session's messages (docs/adr/0079 section 7): counted from the close of
    the session one became, or from its last change if it became none. Run by
    the sweep, per workspace."""
    cutoff = (now or _now()) - messages_svc.RETAIN_AFTER_CLOSE
    ended = select(AgentSession.id).where(AgentSession.closed_at < cutoff)
    gone = await session.execute(
        delete(AgentOrder)
        .where(
            or_(
                AgentOrder.session_id.in_(ended),
                and_(AgentOrder.session_id.is_(None), AgentOrder.state_since < cutoff),
            )
        )
        .returning(AgentOrder.id)
        .execution_options(synchronize_session=False)
    )
    return len(gone.all())


__all__ = [
    "EXPIRES_AFTER",
    "NOT_HEARD_AFTER",
    "UNCERTAIN_AFTER",
    "AgentService",
    "ClaimedOrder",
    "MachineView",
    "ModelName",
    "OrderStatus",
    "OrderView",
    "PendingStop",
    "PlainName",
    "StopView",
    "Stopped",
    "Wanted",
    "admit",
    "forget",
    "instruction",
    "machines",
    "no_folder",
    "orders",
    "poll",
    "purge",
    "register",
    "report",
    "status_of",
    "stop",
    "stops",
    "withdraw",
    "write",
]
