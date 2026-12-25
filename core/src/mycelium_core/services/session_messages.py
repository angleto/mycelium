"""Send, read, claim and settle the messages a person sends to their agent
sessions (docs/adr/0079).

Who may do what is the point of this module, and each answer is decided by
what a message reaches: a session with local tools, possibly in a mode that
acts without asking.

- :func:`send` and :func:`mine` are a person's, and only for sessions they
  opened. Every other caller is refused, the CLI's token included: an agent
  can run the CLI as easily as a person, and an agent that could send could
  drive the person's sessions in every other project from what it read in
  one. Another person's session is answered as absent.
- :func:`claim` and :func:`record_outcome` are the relay's, made with the credential
  that opened the session, the same predicate as a session's reports.

Delivery is at most once: a claim moves the oldest queued message to
``claimed`` under the session's row lock, so two relays of one session
cannot both take it, and nothing is ever queued again on its own.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, cast

from sqlalchemy import and_, delete, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import ForbiddenError, NotFoundError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_session import AgentSession, SessionReporter
from mycelium_core.models.agent_session_message import (
    MAX_BODY_CHARS,
    AgentSessionMessage,
    DrivenFailure,
    MessageKind,
    MessageState,
)
from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.models.membership import Role
from mycelium_core.models.task import Task
from mycelium_core.models.task_lease import LeaseRelease, TaskLease
from mycelium_core.models.user import User
from mycelium_core.services import agent_sessions as sessions_svc
from mycelium_core.services import audit
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import session_resets as resets_svc
from mycelium_core.services.rbac import require_role

#: A message claimed this long ago with no outcome is shown as uncertain:
#: its relay took it and has not said what happened, which a relay that
#: died between the write and the report looks like. A write into a local
#: socket takes milliseconds, so two minutes is never the normal case.
UNCERTAIN_AFTER = dt.timedelta(minutes=2)

#: How long a message outlives its session (docs/adr/0079 §7, Angelo's).
RETAIN_AFTER_CLOSE = dt.timedelta(days=30)

#: The messages the page shows per session.
PER_SESSION = 5

#: How long the outcome of a close stays on the page after the fact: long
#: enough to be read by who asked and looked away, and no list to clear.
CLOSE_SHOWN = dt.timedelta(minutes=15)

#: What a person reads. ``uncertain`` is the one status not stored.
Status = Literal["queued", "claimed", "uncertain", "delivered", "failed", "not_delivered"]


@dataclass(frozen=True, slots=True)
class MessageView:
    id: uuid.UUID
    session_id: uuid.UUID
    kind: MessageKind
    body: str
    status: Status
    status_since: dt.datetime
    created_at: dt.datetime
    failure: str | None


@dataclass(frozen=True, slots=True)
class FreedTask:
    task_id: uuid.UUID
    title: str


@dataclass(frozen=True, slots=True)
class CloseView:
    """What became of a close a person asked for: the request while its
    session is open, and then what the session left (task 32f751d7)."""

    session: AgentSession
    label: str | None
    asked_at: dt.datetime
    status: Status
    status_since: dt.datetime
    failure: str | None
    #: None while the session is open.
    closed_at: dt.datetime | None
    #: Held by the session's agents when the close was asked, and free since.
    freed: list[FreedTask]
    #: Still held by them. A session that ended before its relay answered
    #: leaves its tasks to their deadlines (``agent_sessions.close_session``).
    held: list[sessions_svc.HeldTask]


@dataclass(frozen=True, slots=True)
class Claimed:
    id: uuid.UUID
    kind: MessageKind
    #: What the relay writes into the session, whole: composed here so every
    #: relay, of every host, says where the text came from the same way.
    #: Empty for a close, which writes nothing.
    text: str


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def status_of(m: AgentSessionMessage, at: dt.datetime) -> Status:
    if m.state == MessageState.CLAIMED.value and at - m.state_since > UNCERTAIN_AFTER:
        return "uncertain"
    return cast(Status, m.state)


def view(m: AgentSessionMessage, at: dt.datetime) -> MessageView:
    return MessageView(
        id=m.id,
        session_id=m.session_id,
        kind=MessageKind(m.kind),
        body=m.body,
        status=status_of(m, at),
        status_since=m.state_since,
        created_at=m.created_at,
        failure=m.failure,
    )


async def require_person(session: AsyncSession, org_id: uuid.UUID, actor_id: uuid.UUID) -> None:
    if not (await caller_svc.current(session)).is_person:
        raise ForbiddenError(MessageCode.AGENT_PERSON_ONLY)
    await require_role(session, org_id, actor_id, Role.member)


def can_be_closed(s: AgentSession) -> bool:
    """Whether something on the session's machine carries out a request to
    end it: its relay, or the orchestrator that drives it, which ends every
    session it started whether or not its service takes messages."""
    return s.accepts_messages or s.reported_by == SessionReporter.ORCHESTRATOR.value


async def _own_target(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    session_id: uuid.UUID,
    to_close: bool = False,
) -> AgentSession:
    """An open session the caller opened, whose machine delivers messages.

    FOR NO KEY UPDATE, held to the commit: a reconcile or the idle sweep closes a
    session with a plain UPDATE, which this waits out or makes wait. Read
    without it, a close could commit under an open send, the message would
    commit as queued on a closed session, and a resume would deliver it
    (measured: the guard in test_session_messages failed that way). If the
    close commits first, the row no longer matches and the send is absent.

    Not FOR SHARE: a send then updates the row (``note_person_act``), and two
    of them holding the share each waited for the other (task 8559f395: 12 of
    40 concurrent sends lost to a deadlock). This is the lock that update
    takes, so the second send waits here instead."""
    target = (
        await session.execute(
            select(AgentSession)
            .where(
                AgentSession.id == session_id,
                AgentSession.org_id == org_id,
                AgentSession.opened_by_user_id == actor_id,
                AgentSession.closed_at.is_(None),
            )
            .with_for_update(key_share=True)
        )
    ).scalar_one_or_none()
    if target is None:
        raise NotFoundError(MessageCode.SESSION_NOT_FOUND)
    if not (can_be_closed(target) if to_close else target.accepts_messages):
        raise UnprocessableError(MessageCode.SESSION_MESSAGES_NOT_ACCEPTED)
    return target


async def send(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    session_id: uuid.UUID,
    body: str,
) -> MessageView:
    """Queue a message for an open session the caller opened."""
    await require_person(session, org_id, actor_id)
    text = body.strip()
    if not text or len(text) > MAX_BODY_CHARS:
        raise UnprocessableError(MessageCode.SESSION_MESSAGE_BODY, max=MAX_BODY_CHARS)
    await _own_target(session, org_id=org_id, actor_id=actor_id, session_id=session_id)
    at = _now()
    msg = AgentSessionMessage(
        org_id=org_id,
        session_id=session_id,
        author_user_id=actor_id,
        kind=MessageKind.TEXT.value,
        body=text,
        state=MessageState.QUEUED.value,
        state_since=at,
    )
    session.add(msg)
    await session.flush()
    await sessions_svc.note_person_act(session, session_id=session_id, person_id=actor_id, at=at)
    # The text stays out of the log: it may hold anything the person typed.
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="agent_session_message",
        entity_id=msg.id,
        action="send",
        diff={"session_id": str(session_id)},
    )
    return view(msg, at)


async def request_close(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    session_id: uuid.UUID,
) -> MessageView:
    """Ask the relay of an open session the caller opened to end it.

    It travels as a message, through the same inbox and the same claim, so
    the relay is the one thing that acts on the machine and the server
    knows no host (docs/adr/0079 section 6). The relay ends the host's
    process instead of writing into it, and its outcome closes the session
    and frees what its agents held (:func:`record_outcome`). A request
    already waiting is answered again rather than doubled: closing twice
    asks nothing more."""
    await require_person(session, org_id, actor_id)
    await _own_target(
        session, org_id=org_id, actor_id=actor_id, session_id=session_id, to_close=True
    )
    return await queue_close(session, org_id=org_id, session_id=session_id, author_id=actor_id)


async def queue_close(
    session: AsyncSession, *, org_id: uuid.UUID, session_id: uuid.UUID, author_id: uuid.UUID
) -> MessageView:
    """Write the request to end a session, once. The caller has checked that
    ``author_id`` may ask it and holds the session's row."""
    at = _now()
    pending = (
        await session.execute(
            select(AgentSessionMessage).where(
                AgentSessionMessage.session_id == session_id,
                AgentSessionMessage.kind == MessageKind.CLOSE.value,
                AgentSessionMessage.state.in_(
                    [MessageState.QUEUED.value, MessageState.CLAIMED.value]
                ),
            )
        )
    ).scalar_one_or_none()
    if pending is not None:
        return view(pending, at)
    msg = AgentSessionMessage(
        org_id=org_id,
        session_id=session_id,
        author_user_id=author_id,
        kind=MessageKind.CLOSE.value,
        body="",
        state=MessageState.QUEUED.value,
        state_since=at,
    )
    session.add(msg)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=author_id,
        entity="agent_session_message",
        entity_id=msg.id,
        action="request_close",
        diff={"session_id": str(session_id)},
    )
    return view(msg, at)


async def mine(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    now: dt.datetime | None = None,
) -> list[MessageView]:
    """The caller's latest messages to each open session they opened,
    newest first, :data:`PER_SESSION` per session."""
    await require_person(session, org_id, actor_id)
    at = now or _now()
    rank = (
        func.row_number()
        .over(
            partition_by=AgentSessionMessage.session_id,
            order_by=AgentSessionMessage.created_at.desc(),
        )
        .label("rank")
    )
    ranked = (
        select(AgentSessionMessage.id, rank)
        .join(AgentSession, AgentSession.id == AgentSessionMessage.session_id)
        .where(
            AgentSession.org_id == org_id,
            AgentSession.opened_by_user_id == actor_id,
            AgentSession.closed_at.is_(None),
            AgentSessionMessage.author_user_id == actor_id,
        )
        .subquery()
    )
    rows: Sequence[AgentSessionMessage] = (
        (
            await session.execute(
                select(AgentSessionMessage)
                .join(ranked, ranked.c.id == AgentSessionMessage.id)
                .where(ranked.c.rank <= PER_SESSION)
                .order_by(AgentSessionMessage.session_id, AgentSessionMessage.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [view(m, at) for m in rows]


async def closes(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    now: dt.datetime | None = None,
) -> list[CloseView]:
    """The caller's last close of each session, latest first, while it says
    something: until the session closes, and for :data:`CLOSE_SHOWN` after it
    closed or the close failed.

    A row that disappears says nothing: a person who had closed a session read
    another row and believed the close had failed. Read from the messages and
    the leases, so a reload, or another device, shows the same."""
    if not (await caller_svc.current(session)).is_person:
        return []
    await require_role(session, org_id, actor_id, Role.member)
    at = now or _now()
    recent = at - CLOSE_SHOWN
    # From the sessions still open or just closed, not from every close ever
    # asked: this is read at each poll of an open page.
    last = (
        select(AgentSessionMessage.id)
        .join(AgentSession, AgentSession.id == AgentSessionMessage.session_id)
        .where(
            AgentSessionMessage.org_id == org_id,
            AgentSessionMessage.author_user_id == actor_id,
            AgentSessionMessage.kind == MessageKind.CLOSE.value,
            or_(AgentSession.closed_at.is_(None), AgentSession.closed_at > recent),
        )
        .distinct(AgentSessionMessage.session_id)
        .order_by(AgentSessionMessage.session_id, AgentSessionMessage.created_at.desc())
    )
    rows = (
        await session.execute(
            select(AgentSessionMessage, AgentSession)
            .join(AgentSession, AgentSession.id == AgentSessionMessage.session_id)
            .where(
                AgentSessionMessage.id.in_(last),
                or_(
                    AgentSession.closed_at.is_not(None),
                    AgentSessionMessage.state.in_(
                        [MessageState.QUEUED.value, MessageState.CLAIMED.value]
                    ),
                    and_(
                        AgentSessionMessage.state == MessageState.FAILED.value,
                        AgentSessionMessage.state_since > recent,
                    ),
                ),
            )
            .order_by(AgentSessionMessage.created_at.desc())
        )
    ).all()
    if not rows:
        return []
    workers = (
        (
            await session.execute(
                select(AgentWorker)
                .where(AgentWorker.session_id.in_([s.id for _, s in rows]))
                .order_by(AgentWorker.opened_at.desc())
            )
        )
        .scalars()
        .all()
    )
    held = await sessions_svc.held_tasks(session, [w.id for w in workers], at)
    freed = (
        await session.execute(
            select(AgentWorker.session_id, TaskLease.released_at, Task.id, Task.title)
            .join(AgentWorker, AgentWorker.id == TaskLease.holder_worker_id)
            .join(Task, Task.id == TaskLease.task_id)
            .where(
                AgentWorker.id.in_([w.id for w in workers]),
                TaskLease.released_at >= min(m.created_at for m, _ in rows),
                # Not the tasks the agent finished or passed on in the meantime.
                TaskLease.release_reason.in_(
                    [
                        LeaseRelease.explicit.value,
                        LeaseRelease.expired.value,
                        LeaseRelease.preempted.value,
                    ]
                ),
                Task.deleted_at.is_(None),
            )
            .order_by(TaskLease.released_at)
        )
    ).all()
    out: list[CloseView] = []
    for m, s in rows:
        mine = [w for w in workers if w.session_id == s.id]
        still = [t for w in mine for t in held.get(w.id, [])]
        gone = {
            task_id: FreedTask(task_id=task_id, title=title)
            for sid, released_at, task_id, title in freed
            if sid == s.id and released_at is not None and released_at >= m.created_at
        }
        out.append(
            CloseView(
                session=s,
                label=next((w.label for w in mine if w.label), None),
                asked_at=m.created_at,
                status=status_of(m, at),
                status_since=m.state_since,
                failure=m.failure,
                closed_at=s.closed_at,
                freed=list(gone.values()),
                held=still,
            )
        )
    return out


def _compose(author: str, message_id: uuid.UUID, body: str) -> str:
    return (
        f"Message from {author}, sent from the Mycelium sessions page "
        f"(message {str(message_id)[:8]}):\n\n{body}"
    )


async def claim(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    session_id: uuid.UUID,
    kinds: frozenset[MessageKind] = frozenset({MessageKind.TEXT}),
) -> Claimed | None:
    """Take the oldest queued message of a session this credential opened,
    or None. The session's row is locked for the claim, so two relays of one
    session take different messages or none.

    ``kinds`` is what the relay can carry out. A relay released before
    closes existed says nothing and is given text only: it would write a
    close's empty body into the session and report it delivered, and the
    server would close a session whose process is still running."""
    await sessions_svc.own_open(session, org_id=org_id, actor_id=actor_id, session_id=session_id)
    msg = (
        await session.execute(
            select(AgentSessionMessage)
            .where(
                AgentSessionMessage.session_id == session_id,
                AgentSessionMessage.state == MessageState.QUEUED.value,
                AgentSessionMessage.kind.in_(sorted(k.value for k in kinds)),
            )
            .order_by(AgentSessionMessage.created_at.asc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if msg is None:
        return None
    msg.state = MessageState.CLAIMED.value
    msg.state_since = _now()
    await session.flush()
    if msg.kind == MessageKind.CLOSE.value:
        return Claimed(id=msg.id, kind=MessageKind.CLOSE, text="")
    author = (
        await session.execute(
            select(func.coalesce(User.display_name, User.email)).where(
                User.id == msg.author_user_id
            )
        )
    ).scalar_one()
    return Claimed(id=msg.id, kind=MessageKind.TEXT, text=_compose(author, msg.id, msg.body))


async def record_outcome(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    message_id: uuid.UUID,
    delivered: bool,
    failure: str | None = None,
) -> MessageView:
    """Record what the relay did with a message it claimed. Only from
    ``claimed``, and only the first time: a repeat answers what is stored.

    The session need not be open: one that closed between the write and the
    report was still written to, and saying so is the truth.

    What a first ``delivered`` does besides (docs/adr/0079, amendment of
    2026-12-08): a text written into the session is the prompt of its next
    turn, and the row shows it as such; a close carried out closes the
    session and frees what its agents held, on the authority of the person
    who asked for it.

    From an orchestrator ``failure`` is a :class:`DrivenFailure`."""
    token_id = (await caller_svc.current(session)).token_id
    if token_id is None:
        raise ForbiddenError(MessageCode.SESSION_NEEDS_CREDENTIAL)
    # The session, then the message: the order of every path that opens or
    # closes one and gives up its messages. The other way round, an outcome
    # and a reopening of its session waited for each other, 2 times in 80
    # launched together, and the database cancelled the reopening.
    owner = (
        await session.execute(
            select(AgentSession)
            .where(
                AgentSession.id
                == select(AgentSessionMessage.session_id)
                .where(AgentSessionMessage.id == message_id)
                .scalar_subquery(),
                AgentSession.org_id == org_id,
                AgentSession.opened_by_user_id == actor_id,
                AgentSession.opened_by_token_id == token_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if owner is None:
        raise NotFoundError(MessageCode.SESSION_MESSAGE_NOT_FOUND)
    msg = (
        await session.execute(
            select(AgentSessionMessage)
            .where(AgentSessionMessage.id == message_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if msg is None:
        raise NotFoundError(MessageCode.SESSION_MESSAGE_NOT_FOUND)
    if (
        owner.reported_by == SessionReporter.ORCHESTRATOR.value
        and failure is not None
        and failure not in set(DrivenFailure)
    ):
        raise UnprocessableError(MessageCode.SESSION_MESSAGE_FAILURE_WORDS)
    at = _now()
    if msg.state == MessageState.CLAIMED.value:
        claimed_at = msg.state_since
        msg.state = (MessageState.DELIVERED if delivered else MessageState.FAILED).value
        msg.failure = None if delivered else (failure or "").strip()[:300] or None
        msg.state_since = at
        await session.flush()
        if delivered and msg.kind == MessageKind.CLOSE.value:
            await sessions_svc.close_on_request(
                session, org_id=org_id, session_id=msg.session_id, person_id=msg.author_user_id
            )
        elif delivered and await _is_open(session, msg.session_id):
            # Only on an open session: a closed one keeps no turn. The host's
            # prompt hook fires for the delivered text too (measured on
            # Claude Code 2.1.340), and both reports are one turn: if the
            # hook's got here first, its turn began after the claim and is
            # kept; if this one is first, it names the message, so the
            # hook's report of the same text is not counted again.
            await sessions_svc.record_turn(
                session,
                org_id=org_id,
                session_id=msg.session_id,
                prompt=msg.body,
                at=at,
                unless_begun_after=claimed_at,
                delivered_message_id=msg.id,
            )
    return view(msg, at)


async def _is_open(session: AsyncSession, session_id: uuid.UUID) -> bool:
    closed_at = (
        await session.execute(
            select(AgentSession.closed_at).where(AgentSession.id == session_id).with_for_update()
        )
    ).one_or_none()
    return closed_at is not None and closed_at[0] is None


async def purge_closed(session: AsyncSession, *, now: dt.datetime | None = None) -> int:
    """Delete the messages of sessions closed more than
    :data:`RETAIN_AFTER_CLOSE` ago. Run by the sweep, per workspace."""
    cutoff = (now or _now()) - RETAIN_AFTER_CLOSE
    await resets_svc.purge_closed(session, before=cutoff)
    old_sessions = select(AgentSession.id).where(AgentSession.closed_at < cutoff)
    deleted = await session.execute(
        delete(AgentSessionMessage)
        .where(
            AgentSessionMessage.session_id.in_(old_sessions),
            # A stop an orchestrator has not said the outcome of, handed out
            # or not, however long its machine is off. It carries no words,
            # and dropping it would leave its agent running.
            not_(
                and_(
                    AgentSessionMessage.kind == MessageKind.CLOSE.value,
                    AgentSessionMessage.state.in_(
                        [MessageState.QUEUED.value, MessageState.CLAIMED.value]
                    ),
                    AgentSessionMessage.session_id.in_(
                        select(AgentSession.id).where(
                            AgentSession.reported_by == SessionReporter.ORCHESTRATOR.value
                        )
                    ),
                )
            ),
        )
        .returning(AgentSessionMessage.id)
        .execution_options(synchronize_session=False)
    )
    return len(deleted.all())
