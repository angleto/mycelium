"""Open, report on, reconcile, close and read the sessions a person steers
(docs/adr/0078).

The model module says what a session is and why it is not a worker. This
module is the four writes a host makes and the one read a person makes, and
the shape of each is decided by a failure it prevents:

:func:`open_session` is idempotent on the host's own id, per credential, and
reopens a row it finds closed. A resumed Claude Code session, or a retry
after a lost reply, finds the session it was; the alternative is two rows
for one terminal and the page counting both.

:func:`report` keeps ``attention_since`` when the state did not change. A
``working`` repeated on every tool call must not reset "working for 40 min"
to "working for 2 s".

:func:`reconcile` is the only thing that tells waiting from dead. A session
that waits for its person sends nothing, and neither does one whose terminal
was killed; the server cannot tell the two apart from silence, and must not
guess. The machine can: its host lists the sessions that are alive. So the
host reports that list, and the sessions of that machine and credential that
are not on it are closed, the rest confirmed.

:func:`agent_workers.open_worker` is where the join key is spent: a worker
joins the session the key was issued for. It lives there, not here, because
it is a worker's act and this module already depends on that one.

:func:`overview` is the read, assembled once here so the CLI and the web
group, order and word the same sessions the same way.
"""

from __future__ import annotations

import datetime as dt
import secrets
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Literal, get_args

from sqlalchemy import (
    ColumnElement,
    and_,
    delete,
    func,
    literal,
    or_,
    select,
    true,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from agent_harness_adapters.vocabulary import HostCapability
from mycelium_core import db
from mycelium_core.errors import ForbiddenError, NotFoundError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_session import (
    MAX_SERVICE_NAME_CHARS,
    UNKNOWN_SERVICE,
    AgentSession,
    Attention,
    BlockedOn,
    ResetArm,
    SessionCloseReason,
    SessionReporter,
    SessionStart,
    hash_join_key,
    missing_capabilities,
)
from mycelium_core.models.agent_session_exchange import (
    MAX_PROMPT_CHARS,
    MAX_REPLY_CHARS,
    MAX_TURN_KEY_CHARS,
    AgentSessionExchange,
    AgentSessionMute,
    AgentSessionSeen,
    SessionAlertLevel,
    SessionAlertPref,
)
from mycelium_core.models.agent_session_message import (
    AgentSessionMessage,
    MessageKind,
    MessageState,
)
from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.models.escalation import TaskEscalation
from mycelium_core.models.membership import Role
from mycelium_core.models.task import Task
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.task_move import TaskMove
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.models.verification import Verification
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.redact import redact
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import attention as attention_svc
from mycelium_core.services import attribution, audit
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import time_tracking as time_svc
from mycelium_core.services.attention import AttentionGroup
from mycelium_core.services.rbac import require_role
from mycelium_core.session_excerpt import Excerpt, excerpt

#: A session that says it is working and has not been heard from for this
#: long is shown as gone quiet. Only ``working``: a session waiting for its
#: person sends nothing by design, and its silence says nothing. Fifteen
#: minutes because a single tool call (a test suite, a build) reports only
#: when it ends, and the suites of the projects this serves run for minutes;
#: shorter would mark the normal case as suspect.
QUIET_AFTER = dt.timedelta(minutes=15)

#: A task held this long without a write of its holder on it is shown as a
#: stale hold: the session may well be alive and reporting (that is what
#: ``QUIET_AFTER`` measures), and still be doing nothing on the task it keeps
#: from everyone else. Thirty minutes, the value proposed and accepted on
#: task 1d684424: twice ``QUIET_AFTER``, because a write on the task comes
#: after the work it records (a test run, a build), never during it, so the
#: margin has to cover a whole step and not only one tool call. What it does
#: not cover: a holder that writes only somewhere else (a note, a commit)
#: while it works on the task reads as stale here.
STALE_HOLD_AFTER = dt.timedelta(minutes=30)

#: How recently a session must have been heard from for :func:`reconcile`
#: to leave it open although the host did not list it. The host reads its
#: list before the call reaches the server, and a session that opened in
#: between is not on the list but is alive. A margin on the server's own
#: clock rather than a time the host sends, so a host whose clock is off
#: cannot close what it should not. The cost: a session that died less than
#: this long ago survives until the next reconcile.
RECONCILE_GRACE = dt.timedelta(minutes=2)

_KEY_BYTES = 32


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _clip(value: str | None, n: int) -> str | None:
    value = (value or "").strip()
    return value[:n] or None


async def _caller_binding(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID | None]:
    """The calling token and the identity behind it, or a refusal.

    A session is opened by a host's hooks, which run with a credential of
    their own. A person's browser has none to bind the row to, and a model
    without a token would be bound to the person; both are refused, the same
    way ``open_worker`` refuses them."""
    caller = await caller_svc.current(session)
    if caller.token_id is None:
        raise ForbiddenError(MessageCode.SESSION_NEEDS_CREDENTIAL)
    identity_id = await workers_svc.caller_identity(
        session, org_id=org_id, actor_id=actor_id, token_id=caller.token_id
    )
    return caller.token_id, identity_id


async def own_open(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    session_id: uuid.UUID,
    lock: bool = True,
) -> AgentSession:
    """An open session this credential opened, locked for the write unless
    ``lock`` is off, or not
    found. Another credential's session is answered as absent: reporting on
    it would put words in a session that did not say them."""
    token_id, _ = await _caller_binding(session, org_id=org_id, actor_id=actor_id)
    stmt = select(AgentSession).where(
        AgentSession.id == session_id,
        AgentSession.org_id == org_id,
        AgentSession.opened_by_user_id == actor_id,
        AgentSession.opened_by_token_id == token_id,
        AgentSession.closed_at.is_(None),
    )
    if lock:
        stmt = stmt.with_for_update()
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise NotFoundError(MessageCode.SESSION_NOT_FOUND)
    return row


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
    new_arm: ResetArm | None = None,
    succeeds_session_id: uuid.UUID | None = None,
    start: SessionStart | None = None,
    person_prompts_reported: bool = False,
) -> tuple[AgentSession, str]:
    """Open the session the host calls ``host_ref``, or find the one this
    credential already opened under it, and return it with its join key.

    ``join_key`` is the key the host was given last time, if it kept it. It
    is kept when it matches: the agent inside the session was handed that
    key in its context at the start, and a reopening that replaced it would
    make that context stale while the session is the same one. Measured on
    2026-11-26, end to end: a reopening that rotated the key left the
    agent's ``worker_open`` refused. A key that does not match, or none, gets
    a new one; only the hash is stored, so a lost key cannot be returned.

    Reopening a closed row is what a resume after ``SessionEnd`` needs, and
    a session closed as idle that turns out to be alive comes back the same
    way, on its next event, with its history.

    ``accepts_messages`` is what the host says now, on every opening: a
    machine that stopped running relays stops offering a composer at its
    next session start.

    ``new_arm`` and ``succeeds_session_id`` are written only when the row is
    created (docs/adr/0119): the arm of the restart experiment is assigned
    once, and a reopening keeps it. ``session_resets.open_session`` decides
    both; nothing else passes them.

    ``start`` is why the host started: a compaction or a resume of a
    session still open here continues the conversation the row shows, so
    its attention and the time it entered it are kept. Reset to
    ``your_turn``, a compaction in the middle of a run showed the session
    waiting and began a new wait (session d0da24c2, 20 December 2026).
    Any other start, or a row the server closed, begins as ``your_turn``.

    ``agent`` is the service's key. ``agent_name`` and ``capabilities`` are
    what it declares of itself; an opening that leaves them out keeps what an
    earlier one said. ``reported_by`` is who reports the session from now on.

    ``person_prompts_reported`` is what the host says now, on every
    opening, like ``accepts_messages``: that its reports carry when the
    person last prompted (:func:`report`)."""
    await require_role(session, org_id, actor_id, Role.member)
    token_id, identity_id = await _caller_binding(session, org_id=org_id, actor_id=actor_id)
    ref = _clip(host_ref, 128)
    if ref is None:
        raise UnprocessableError(MessageCode.SESSION_HOST_REF_REQUIRED)
    at = _now()
    row = (
        await session.execute(
            select(AgentSession)
            .where(
                AgentSession.opened_by_token_id == token_id,
                AgentSession.agent == agent,
                AgentSession.host_ref == ref,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    reopened = row is not None and row.closed_at is not None
    continues = (
        row is not None
        and row.closed_at is None
        and start in (SessionStart.RESUME, SessionStart.COMPACT)
    )
    if row is None:
        row = AgentSession(
            org_id=org_id,
            opened_by_user_id=actor_id,
            opened_by_identity_id=identity_id,
            opened_by_token_id=token_id,
            agent=agent,
            host_ref=ref,
            opened_at=at,
            reset_arm=new_arm.value if new_arm else None,
            succeeds_session_id=succeeds_session_id,
        )
        session.add(row)
    elif row.org_id != org_id:
        # One credential, one workspace: a token bound to another workspace
        # never reaches this one. Answered as absent all the same.
        raise NotFoundError(MessageCode.SESSION_NOT_FOUND)
    row.project = _clip(project, 128) or row.project
    row.machine = _clip(machine, 128) or row.machine
    row.title = _clip(title, 200) or row.title
    row.model = _clip(model, 128) or row.model
    if not continues:
        row.attention = Attention.YOUR_TURN.value
        row.blocked_on = None
        row.attention_since = at
        row.person_idle_at = None
    row.last_seen_at = at
    row.closed_at = None
    row.closed_reason = None
    row.agent_name = _clip(agent_name, MAX_SERVICE_NAME_CHARS) or row.agent_name
    if capabilities is not None:
        said = set(capabilities)
        row.capabilities = [c.value for c in HostCapability if c in said]
    if row.reported_by != reported_by.value and row.id is not None:
        # Taken from the orchestrator to a terminal, or back: what was asked
        # of the other is not for this one. A stop left from before would end
        # the terminal the person has just opened.
        await _abandon_queued(session, [row.id], at, taken_over=True)
    row.reported_by = reported_by.value
    row.accepts_messages = accepts_messages
    row.person_prompts_reported = person_prompts_reported
    presented = (join_key or "").strip()
    if (
        presented
        and row.join_key_hash
        and secrets.compare_digest(row.join_key_hash, hash_join_key(presented))
    ):
        key = presented
    else:
        key = secrets.token_urlsafe(_KEY_BYTES)
        row.join_key_hash = hash_join_key(key)
    row.version = (row.version or 0) + 1
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="agent_session",
        entity_id=row.id,
        action="reopen" if reopened else "open",
        diff={"project": row.project or "", "machine": row.machine or ""},
    )
    return row, key


async def report(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    session_id: uuid.UUID,
    attention: Attention,
    blocked_on: BlockedOn | None = None,
    title: str | None = None,
    model: str | None = None,
    prompt: str | None = None,
    reply: str | None = None,
    turn: str | None = None,
    person_idle: bool = False,
    person_prompt_at: dt.datetime | None = None,
) -> AgentSession:
    """Record what the session says about itself now.

    ``person_prompt_at`` is the host saying when the person last prompted
    in the session, as its own record shows it: an act of the person
    (:func:`note_person_act`), at that time or now, whichever is earlier, so
    a machine whose clock runs ahead cannot place an act in the future. A
    host that said at the opening that it reports this
    (``person_prompts_reported``) is believed only through it: its
    ``prompt`` may be a background task's notification, which reaches the
    prompt hook of Claude Code as a prompt (measured on 2.1.353, 21 December
    2026). For any other host a ``prompt`` is the person's act, as before.
    A report that carries the time says so as well as the opening does: a
    session open when its CLI is upgraded has no new opening to say it in.

    ``person_idle`` is the host saying its person has not touched the
    session since the current wait began (Claude Code's ``idle_prompt``,
    about a minute after a turn ends with nothing typed). It goes with a
    wait, never with ``working``, and is kept on the row until the attention
    changes: it is what lets the person be told a session waits for them
    when they are away, and not while they sit at it.

    ``blocked_on`` goes with ``blocked`` and with nothing else, refused
    rather than dropped: a caller that sends ``working`` with a reason has a
    bug the row should not hide. Not audited: it changes on every turn, and
    the row itself is the record of the last claim.

    ``prompt`` begins a turn and ``reply`` ends it (:func:`record_turn`):
    the host sends the person's prompt with ``working`` and the agent's
    answer with ``your_turn``, redacted on its machine and again by
    :func:`record_turn`.

    ``turn`` names the turn the report belongs to. A ``your_turn`` known to
    end a turn other than the one the row shows (:func:`_ends_another_turn`)
    is the late end of an earlier turn: the session is already working on
    the next, so neither its answer nor its attention is recorded, only
    that the session was heard from."""
    if (attention is Attention.BLOCKED) != (blocked_on is not None):
        raise UnprocessableError(MessageCode.SESSION_BLOCKED_ON_MISMATCH)
    if person_idle and attention is Attention.WORKING:
        raise UnprocessableError(MessageCode.SESSION_IDLE_WHILE_WORKING)
    row = await own_open(session, org_id=org_id, actor_id=actor_id, session_id=session_id)
    # A report is the session's sign of life, and so of the workers it opened:
    # the leases they hold live on (migration 0098). A worker with no session
    # lives only on its own calls (``db._stamp_seen``).
    await db.keep_leases_alive(session, await _workers_of(session, [row.id]))
    at = _now()
    if person_prompt_at is not None:
        row.person_prompts_reported = True
        await note_person_act(
            session,
            session_id=row.id,
            person_id=row.opened_by_user_id,
            at=min(person_prompt_at, at),
        )
    elif prompt is not None and not row.person_prompts_reported:
        await note_person_act(session, session_id=row.id, person_id=row.opened_by_user_id, at=at)
    key = _clip(turn, MAX_TURN_KEY_CHARS)
    if attention is Attention.YOUR_TURN and prompt is None:
        current = await _stored_turn(session, row.id)
        if _ends_another_turn(current, key):
            if current is not None and key is None:
                current.prompts_unanswered = 0
            row.last_seen_at = at
            row.version += 1
            await session.flush()
            return row
        if current is not None and key is None and reply is None:
            # An end with no answer still ends the open turn: it is all the
            # released CLI sends at every Stop. Left open, the next message
            # from the page would count as a second turn crossing the first,
            # and the end of its own turn would be dropped. An end with an
            # answer is counted by record_turn, which pairs it first.
            current.prompts_unanswered = 0
    if prompt is not None or reply is not None:
        await record_turn(
            session,
            org_id=org_id,
            session_id=row.id,
            prompt=prompt,
            reply=reply,
            turn=key,
            at=at,
        )
    changed = row.attention != attention.value or row.blocked_on != (
        blocked_on.value if blocked_on else None
    )
    if changed:
        row.attention = attention.value
        row.blocked_on = blocked_on.value if blocked_on else None
        row.attention_since = at
        row.person_idle_at = None
    if person_idle and row.person_idle_at is None:
        row.person_idle_at = at
    row.title = _clip(title, 200) or row.title
    row.model = _clip(model, 128) or row.model
    row.last_seen_at = at
    row.version += 1
    await session.flush()
    return row


async def note_person_act(
    session: AsyncSession,
    *,
    session_id: uuid.UUID,
    person_id: uuid.UUID,
    at: dt.datetime,
) -> None:
    """Record that the session's person acted on it at ``at``: it ends the
    wait the session was in, and what the session asks next is a new one
    (``decision_deadlines.tell_waiting_sessions``). The latest act wins, so
    a report that arrives late cannot move it back. Another person's act
    is not this one's: a member who marks someone else's session seen has
    not answered it."""
    await session.execute(
        update(AgentSession)
        .where(AgentSession.id == session_id, AgentSession.opened_by_user_id == person_id)
        .values(person_acted_at=func.greatest(func.coalesce(AgentSession.person_acted_at, at), at))
    )


async def _abandon_queued(
    session: AsyncSession,
    session_ids: Sequence[uuid.UUID],
    at: dt.datetime,
    *,
    keep_stops_of_driven: bool = False,
    taken_over: bool = False,
) -> None:
    """Every message still queued for these sessions will never be sent.

    Called in the transaction that closes them, by each of the three paths
    that close a session. Stored rather than read off the closed row, because
    a closed row can be reopened by a resume, and its new relay must not
    claim what the page already showed as not delivered (docs/adr/0079 §3).
    A ``claimed`` message is left alone: its relay may have written it
    already, and its outcome, or its silence, says what happened.

    ``keep_stops_of_driven`` is the idle sweep's: silence is all it knows, and
    the agent of a session an orchestrator drives outlives its orchestrator
    (docs/adr/0121, amendment of 2026-12-22, decision 8). A stop waiting for
    it is handed out when the machine is back.

    ``taken_over``: who reports the session changed. A stop already handed
    out is given up too, since it is handed out again until it has an
    outcome: left ``claimed``, it ended the terminal the person had moved
    the session to, and stood in the way of a new one."""
    if not session_ids:
        return
    abandoned = [
        AgentSessionMessage.session_id.in_(session_ids),
        AgentSessionMessage.state == MessageState.QUEUED.value,
    ]
    if taken_over:
        abandoned[1] = or_(
            AgentSessionMessage.state == MessageState.QUEUED.value,
            and_(
                AgentSessionMessage.kind == MessageKind.CLOSE.value,
                AgentSessionMessage.state == MessageState.CLAIMED.value,
            ),
        )
    if keep_stops_of_driven:
        driven = select(AgentSession.id).where(
            AgentSession.id.in_(session_ids),
            AgentSession.reported_by == SessionReporter.ORCHESTRATOR.value,
        )
        abandoned.append(
            or_(
                AgentSessionMessage.kind != MessageKind.CLOSE.value,
                AgentSessionMessage.session_id.not_in(driven),
            )
        )
    # In the order ``agent_orders`` hands stops out: it locks messages without
    # their sessions, so the lock on these does not keep it away.
    held = (
        (
            await session.execute(
                select(AgentSessionMessage.id)
                .where(*abandoned)
                .order_by(AgentSessionMessage.created_at.asc(), AgentSessionMessage.id)
                .with_for_update(key_share=True)
            )
        )
        .scalars()
        .all()
    )
    await session.execute(
        update(AgentSessionMessage)
        .where(AgentSessionMessage.id.in_(held))
        .values(state=MessageState.NOT_DELIVERED.value, state_since=at)
        .execution_options(synchronize_session=False)
    )


async def _lock_in_order(session: AsyncSession, *which: ColumnElement[bool]) -> Sequence[uuid.UUID]:
    """Lock the sessions that match, lowest id first, and return them.

    Whatever locks several sessions does it in this order (a stop does too,
    ``agent_orders.stop``). An UPDATE of many rows locks them as the database
    finds them: a stop and a :func:`reconcile` of 8 sessions launched
    together deadlocked 1 time in 60, and the person's stop was cancelled."""
    return (
        (
            await session.execute(
                select(AgentSession.id)
                .where(*which)
                .order_by(AgentSession.id)
                .with_for_update(key_share=True)
            )
        )
        .scalars()
        .all()
    )


async def _forget_turns(session: AsyncSession, session_ids: Sequence[uuid.UUID]) -> None:
    """A closed session keeps nothing of what was said in it: its last
    exchange and every person's seen mark go in the transaction that closes
    it (docs/adr/0079, amendment of 2026-12-08). Called by each of the three
    close paths, beside :func:`_abandon_queued`."""
    if not session_ids:
        return
    for model in (AgentSessionExchange, AgentSessionSeen, AgentSessionMute):
        await session.execute(
            delete(model)
            .where(model.session_id.in_(session_ids))
            .execution_options(synchronize_session=False)
        )


async def _workers_of(session: AsyncSession, session_ids: Sequence[uuid.UUID]) -> list[uuid.UUID]:
    if not session_ids:
        return []
    return list(
        (
            await session.execute(
                select(AgentWorker.id).where(AgentWorker.session_id.in_(session_ids))
            )
        )
        .scalars()
        .all()
    )


async def close_session(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    session_id: uuid.UUID,
) -> AgentSession:
    """The host says the session ended. Its workers are left alone: they are
    bound to the agent's credential, not to this one, and what they hold is
    freed by their own close or by their deadlines, never by a session row.
    Their timers end now: an agent's time is its session's (docs/adr/0083)."""
    row = await own_open(session, org_id=org_id, actor_id=actor_id, session_id=session_id)
    at = _now()
    await time_svc.end_for_workers(
        session, worker_ids=await _workers_of(session, [row.id]), actor_id=actor_id, at=at
    )
    row.closed_at = at
    row.closed_reason = SessionCloseReason.ENDED.value
    row.last_seen_at = at
    row.version += 1
    await session.flush()
    await _abandon_queued(session, [row.id], at)
    await _forget_turns(session, [row.id])
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="agent_session",
        entity_id=row.id,
        action="close",
        diff={"reason": SessionCloseReason.ENDED.value},
    )
    return row


@dataclass(frozen=True, slots=True)
class Reconciled:
    confirmed: list[uuid.UUID]
    closed: list[uuid.UUID]


async def reconcile(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    agent: str,
    machine: str,
    alive: Iterable[str],
    reported_by: SessionReporter = SessionReporter.HOOKS,
) -> Reconciled:
    """The host on ``machine`` lists the sessions it has alive; the open
    sessions this credential opened there are confirmed if listed and closed
    as gone if not.

    Scoped to this credential AND this machine, both: a credential copied to
    a second machine must not close the first machine's sessions because the
    second does not list them. And to the sessions ``reported_by`` reports: a
    host need not list a session the orchestrator drives, nor the orchestrator
    one a person started, so neither closes the other's. A session heard from within
    :data:`RECONCILE_GRACE` is never closed here, listed or not.
    """
    await require_role(session, org_id, actor_id, Role.member)
    token_id, _ = await _caller_binding(session, org_id=org_id, actor_id=actor_id)
    where_machine = _clip(machine, 128)
    if where_machine is None:
        raise UnprocessableError(MessageCode.SESSION_MACHINE_REQUIRED)
    refs = sorted({r for r in (_clip(x, 128) for x in alive) if r})
    at = _now()
    mine = and_(
        AgentSession.org_id == org_id,
        AgentSession.opened_by_user_id == actor_id,
        AgentSession.opened_by_token_id == token_id,
        AgentSession.agent == agent,
        AgentSession.reported_by == reported_by.value,
        AgentSession.machine == where_machine,
        AgentSession.closed_at.is_(None),
    )
    held = await _lock_in_order(session, mine)
    confirmed = (
        (
            await session.execute(
                update(AgentSession)
                .where(AgentSession.id.in_(held), AgentSession.host_ref.in_(refs))
                .values(last_seen_at=at)
                .returning(AgentSession.id)
                .execution_options(synchronize_session=False)
            )
        )
        .scalars()
        .all()
        if refs
        else []
    )
    gone = (
        (
            await session.execute(
                update(AgentSession)
                .where(
                    AgentSession.id.in_(held),
                    AgentSession.host_ref.not_in(refs) if refs else true(),
                    AgentSession.last_seen_at < at - RECONCILE_GRACE,
                )
                .values(
                    closed_at=at,
                    closed_reason=SessionCloseReason.GONE.value,
                    version=AgentSession.version + 1,
                )
                .returning(AgentSession.id)
                .execution_options(synchronize_session=False)
            )
        )
        .scalars()
        .all()
    )
    await _abandon_queued(session, gone, at)
    await _forget_turns(session, gone)
    # Gone without saying so: its agents' timers end at their last sign of
    # life, not at this reconcile (docs/adr/0083).
    await time_svc.end_for_workers(
        session, worker_ids=await _workers_of(session, gone), actor_id=actor_id, at=None
    )
    for sid in gone:
        await audit.log(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="agent_session",
            entity_id=sid,
            action="close",
            diff={"reason": SessionCloseReason.GONE.value},
        )
    return Reconciled(confirmed=list(confirmed), closed=list(gone))


async def close_idle(
    session: AsyncSession,
    *,
    idle_for: dt.timedelta,
    limit: int = 200,
    now: dt.datetime | None = None,
) -> list[uuid.UUID]:
    """Close the sessions nothing has been heard from for ``idle_for`` and
    that have no open worker.

    The backstop for a machine that never comes back: :func:`reconcile`
    closes what died on a machine the next time anything runs there, and a
    machine that was switched off for good runs nothing. The bound is long
    (see ``agent_session_idle_close_seconds``) because a session waiting for
    its person is silent by design, and closing it costs a wrong page until
    its next event reopens it."""
    at = now or _now()
    cutoff = at - idle_for
    open_worker = (
        select(AgentWorker.id)
        .where(AgentWorker.session_id == AgentSession.id, AgentWorker.closed_at.is_(None))
        .exists()
    )
    idle = and_(AgentSession.closed_at.is_(None), AgentSession.last_seen_at < cutoff, ~open_worker)
    candidates = (
        select(AgentSession.id)
        .where(idle)
        .order_by(AgentSession.last_seen_at.asc())
        .limit(limit)
        .scalar_subquery()
    )
    held = await _lock_in_order(session, AgentSession.id.in_(candidates), idle)
    closed = (
        await session.execute(
            update(AgentSession)
            .where(AgentSession.id.in_(held), idle)
            .values(
                closed_at=at,
                closed_reason=SessionCloseReason.IDLE.value,
                version=AgentSession.version + 1,
            )
            .returning(AgentSession.id, AgentSession.org_id)
            .execution_options(synchronize_session=False)
        )
    ).all()
    await _abandon_queued(session, [row.id for row in closed], at, keep_stops_of_driven=True)
    await _forget_turns(session, [row.id for row in closed])
    for row in closed:
        await audit.log(
            session,
            org_id=row.org_id,
            actor_id=None,
            entity="agent_session",
            entity_id=row.id,
            action="close",
            diff={"reason": SessionCloseReason.IDLE.value},
        )
    return [row.id for row in closed]


def _stored_text(value: str | None, n: int) -> str | None:
    """A prompt or an answer as the row keeps it: redacted, then clipped.
    In that order, so a clip cannot cut a secret in two and leave a piece
    no rule recognises."""
    if value is None:
        return None
    value = redact(value).strip()
    return value[:n] or None


async def _stored_turn(session: AsyncSession, session_id: uuid.UUID) -> AgentSessionExchange | None:
    return (
        await session.execute(
            select(AgentSessionExchange)
            .where(AgentSessionExchange.session_id == session_id)
            .with_for_update()
        )
    ).scalar_one_or_none()


def _ends_another_turn(current: AgentSessionExchange | None, key: str | None) -> bool:
    """Whether the end of a turn (an answer, a ``your_turn``) is known to
    belong to a turn other than the one stored.

    With a key, any key but the stored one is another turn. Without one, an
    end is another turn's when more than one turn without a key began since
    the last end: it cannot end the last of them before the first. Two
    reports of one turn are one turn here, not two: the delivery of a page
    message and the host's report of the same text (:func:`record_turn`).
    A host that names no turn thus keeps its answers in the ordinary case,
    one turn then its end, and loses them when two turns cross, rather than
    showing one under the other's prompt."""
    if current is None:
        return False
    if key is not None:
        return current.turn_key != key
    return current.turn_key is None and current.prompts_unanswered > 1


async def record_turn(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    session_id: uuid.UUID,
    prompt: str | None = None,
    reply: str | None = None,
    turn: str | None = None,
    at: dt.datetime | None = None,
    unless_begun_after: dt.datetime | None = None,
    delivered_message_id: uuid.UUID | None = None,
) -> None:
    """Overwrite the session's last exchange.

    A prompt begins a turn: the previous prompt and answer are replaced, not
    kept beside it, so the row says only what the last turn was about and
    the store never holds more than one turn (the retention bound of
    docs/adr/0079, amendment of 2026-12-08). Called with the session row
    already checked and locked by the caller: by :func:`report` for the
    opening credential, and by the delivery of a person's message, which is
    a prompt too. The lock is what serialises two writes on one session.

    ``turn`` is the turn's identity, as the host names it with the prompt
    and again with the answer (Claude Code's ``prompt_id``). The hooks run
    asynchronously, so an answer can arrive after the next turn's prompt. An
    answer is stored only when it ends the stored turn
    (:func:`_ends_another_turn`), and otherwise dropped, because the row
    would show one turn's prompt answered by another's. A prompt naming the
    turn already stored (sent again, or arriving after its own answer)
    keeps that answer.

    The delivery of a message from the page is a prompt too, and so is the
    host's own report of it: its prompt hook fires for the delivered text.
    The two reports are one turn, whichever arrives first:

    - ``unless_begun_after``: the delivery writes its prompt unless a turn
      began after the message was claimed. Such a turn can only be the
      host's report of the delivered message (or of a later prompt), and
      the delivery must not replace it, nor count as a second turn.
    - ``delivered_message_id``: the delivery that does write its prompt
      names the message, and a host's prompt without a key carrying the
      same text, while it is still named, is that turn reported again: it
      keeps the row and its count, and clears the name, so a later prompt
      with the same text begins a turn of its own. Another delivery is never
      that report, whatever its text: it begins a turn. A host with a key
      replaces the delivered turn with its own key, as any keyed prompt
      does, and is paired by it.

    Both texts are redacted here (:mod:`mycelium_core.redact`), whatever the
    caller did before: this is the only path that writes the row, so a
    message body from the page and a host that does not redact are covered
    by the same rules as the hook that does."""
    at = at or _now()
    p = _stored_text(prompt, MAX_PROMPT_CHARS)
    r = _stored_text(reply, MAX_REPLY_CHARS)
    key = _clip(turn, MAX_TURN_KEY_CHARS)
    current = await _stored_turn(session, session_id)
    if prompt is not None:
        if (
            unless_begun_after is not None
            and current is not None
            and current.turn_started_at > unless_begun_after
        ):
            return
        if current is not None and key is not None and current.turn_key == key:
            current.prompt = p
            if r is not None:
                current.reply, current.reply_at = r, at
            await session.flush()
            return
        # A delivery is never the host's report of another delivery: the
        # released CLI (2.6.4) sends no prompt, so nothing clears the name,
        # and two page messages with the same text ("continua") would be
        # merged into one turn whose start and touched tasks are the first's
        # (verification of task 7150f74f, round 3).
        if (
            current is not None
            and key is None
            and delivered_message_id is None
            and current.delivered_message_id is not None
            and current.prompt == p
        ):
            current.delivered_message_id = None
            await session.flush()
            return
        # Only "one" and "more than one" matter, so the count stops at two.
        unanswered = 0
        if key is None and r is None:
            before = current.prompts_unanswered if current and current.turn_key is None else 0
            unanswered = min(before + 1, 2)
        values = {
            "turn_started_at": at,
            "turn_key": key,
            "prompt": p,
            "reply": r,
            "reply_at": at if r is not None else None,
            "prompts_unanswered": unanswered,
            "delivered_message_id": delivered_message_id,
        }
        await session.execute(
            pg_insert(AgentSessionExchange)
            .values(session_id=session_id, org_id=org_id, **values)
            .on_conflict_do_update(index_elements=[AgentSessionExchange.session_id], set_=values)
        )
        if current is not None:
            await session.refresh(current)
        return
    if r is None:
        return
    if current is None:
        session.add(
            AgentSessionExchange(
                session_id=session_id,
                org_id=org_id,
                turn_started_at=at,
                turn_key=key,
                prompt=None,
                reply=r,
                reply_at=at,
                prompts_unanswered=0,
            )
        )
    elif not _ends_another_turn(current, key) and (key is not None or current.prompts_unanswered):
        current.reply, current.reply_at = r, at
        current.prompts_unanswered = 0
    elif key is None:
        # Dropped; the count starts again, so one lost answer does not
        # leave every later one of the session unpaired.
        current.prompts_unanswered = 0
    await session.flush()


async def _hold_open(session: AsyncSession, org_id: uuid.UUID, session_id: uuid.UUID) -> None:
    """Lock an open session before writing what a person keeps on it.

    A close locks the session and then deletes those rows
    (:func:`_forget_turns`). Written before the session was locked, a seen
    mark and a close waited for each other: 100 calls cancelled in 60 rounds
    of two marks and an idle sweep launched together. A mute written while
    the session closed stayed on the closed session."""
    if not await _lock_in_order(
        session,
        AgentSession.id == session_id,
        AgentSession.org_id == org_id,
        AgentSession.closed_at.is_(None),
    ):
        raise NotFoundError(MessageCode.SESSION_NOT_FOUND)


async def mark_seen(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    session_id: uuid.UUID,
) -> dt.datetime:
    """The caller has read the session's last turn. A finished session
    leaves the group that waits for this person, and for nobody else, until
    its next turn ends; it stays open, and a blocked one stays where it is,
    because it cannot go on whatever the person has read. For the session's
    own person it is an act (:func:`note_person_act`): the page marks a
    session seen when the person opens it from a message's link.

    A person's act: an agent that could mark sessions seen could empty the
    group that tells the person who needs them."""
    if not (await caller_svc.current(session)).is_person:
        raise ForbiddenError(MessageCode.AGENT_PERSON_ONLY)
    await require_role(session, org_id, actor_id, Role.member)
    await _hold_open(session, org_id, session_id)
    at = _now()
    await session.execute(
        pg_insert(AgentSessionSeen)
        .values(session_id=session_id, user_id=actor_id, org_id=org_id, seen_at=at)
        .on_conflict_do_update(
            index_elements=[AgentSessionSeen.session_id, AgentSessionSeen.user_id],
            set_={"seen_at": at},
        )
    )
    await note_person_act(session, session_id=session_id, person_id=actor_id, at=at)
    return at


async def _person_act(session: AsyncSession, org_id: uuid.UUID, actor_id: uuid.UUID) -> None:
    """What a person decides about being told: an agent that could decide
    it could keep a person from hearing that a session needs them."""
    if not (await caller_svc.current(session)).is_person:
        raise ForbiddenError(MessageCode.AGENT_PERSON_ONLY)
    await require_role(session, org_id, actor_id, Role.member)


async def set_muted(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    session_id: uuid.UUID,
    muted: bool,
) -> bool:
    """Silence one open session for the caller, or lift it. A silenced
    session tells the caller nothing while it waits; the page still shows
    it, and the silence ends when the session closes."""
    await _person_act(session, org_id, actor_id)
    await _hold_open(session, org_id, session_id)
    if muted:
        await session.execute(
            pg_insert(AgentSessionMute)
            .values(session_id=session_id, user_id=actor_id, org_id=org_id, muted_at=_now())
            .on_conflict_do_nothing(
                index_elements=[AgentSessionMute.session_id, AgentSessionMute.user_id]
            )
        )
    else:
        await session.execute(
            delete(AgentSessionMute).where(
                AgentSessionMute.session_id == session_id,
                AgentSessionMute.user_id == actor_id,
            )
        )
    return muted


async def alert_level(
    session: AsyncSession, *, org_id: uuid.UUID, user_id: uuid.UUID
) -> SessionAlertLevel:
    """Which waiting sessions of the workspace are told to this person."""
    level = (
        await session.execute(
            select(SessionAlertPref.level).where(
                SessionAlertPref.org_id == org_id, SessionAlertPref.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    return SessionAlertLevel(level) if level else SessionAlertLevel.ALL


async def set_alert_level(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    level: SessionAlertLevel,
) -> SessionAlertLevel:
    """Choose which waiting sessions of the workspace are told to you: all,
    only those that cannot go on without you, or none."""
    await _person_act(session, org_id, actor_id)
    await session.execute(
        pg_insert(SessionAlertPref)
        .values(org_id=org_id, user_id=actor_id, level=level.value)
        .on_conflict_do_update(
            index_elements=[SessionAlertPref.org_id, SessionAlertPref.user_id],
            set_={"level": level.value, "updated_at": _now()},
        )
    )
    return level


async def close_on_request(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    session_id: uuid.UUID,
    person_id: uuid.UUID,
    asked_by: Literal["person", "rule"] = "person",
) -> list[uuid.UUID]:
    """Close a session a person asked to close, once its relay says the
    host's process has ended, and free what its agents held. Returns the
    tasks freed.

    The session may already be closed: ending the process runs the host's
    own ``SessionEnd``, which closes it through :func:`close_session` and
    usually arrives first. Its workers are closed either way. That is what
    this path adds to a session that ends on its own, whose workers are left
    to their own close and deadlines: here a person said the work is over,
    and the process is known to be gone, so nothing is still writing under
    those leases (docs/adr/0079, amendment of 2026-12-08).

    ``asked_by`` is ``rule`` for a reset (docs/adr/0119): the boundary rule
    decided it, on the standing authorization of ``person_id``, who opened
    the session. There the process goes on, and what ended is its
    conversation: the launcher typed /clear, and the successor that opened
    is the proof; no relay is involved.
    The workers closed are the ones joined to the ended conversation; the
    successor opens its own. The log says which it was."""
    row = (
        await session.execute(
            select(AgentSession)
            .where(AgentSession.id == session_id, AgentSession.org_id == org_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        return []
    worker_ids = list(
        (
            await session.execute(
                select(AgentWorker.id).where(
                    AgentWorker.session_id == row.id, AgentWorker.closed_at.is_(None)
                )
            )
        )
        .scalars()
        .all()
    )
    if row.closed_at is None:
        at = _now()
        row.closed_at = at
        row.closed_reason = SessionCloseReason.ENDED.value
        row.last_seen_at = at
        row.version += 1
        await session.flush()
        await _abandon_queued(session, [row.id], at)
        await _forget_turns(session, [row.id])
        await audit.log(
            session,
            org_id=org_id,
            actor_id=person_id,
            entity="agent_session",
            entity_id=row.id,
            action="close",
            diff={"reason": SessionCloseReason.ENDED.value, "asked_by": asked_by},
        )
    return await workers_svc.close_for_person(
        session, org_id=org_id, person_id=person_id, worker_ids=worker_ids
    )


# ---------------------------------------------------------------------------
# The read a person makes.
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HeldTask:
    task_id: uuid.UUID
    title: str
    expires_at: dt.datetime
    #: Since when the holder has written nothing on the task: its last write
    #: there, or the taking of the lease when it wrote nothing since.
    idle_since: dt.datetime
    #: Held, live, and idle for more than :data:`STALE_HOLD_AFTER`.
    stale: bool


@dataclass(frozen=True, slots=True)
class TouchedTask:
    """A task the session acted on in its last turn, with its state now."""

    task_id: uuid.UUID
    title: str
    state: str
    #: An escalation on it is open: it waits for a person's decision.
    escalated: bool
    touched_at: dt.datetime


@dataclass(frozen=True, slots=True)
class Turn:
    """The session's last exchange (docs/adr/0079, amendment of
    2026-12-08): what the person asked, what the agent answered, and the
    two pieces of the answer the row shows."""

    started_at: dt.datetime
    prompt: str | None
    reply: str | None
    reply_at: dt.datetime | None
    excerpt: Excerpt


#: How many touched tasks a row lists; the rest are counted. Three, because
#: a turn that touched more is a batch, and the row says how many more
#: rather than growing into a list the page has to scroll past.
TOUCHED_SHOWN = 3


@dataclass(slots=True)
class SessionView:
    """One row of the page: a session, or a worker that joined none.

    ``group`` and ``order`` are decided here and nowhere else, so the CLI and
    the web cannot disagree about which session needs the person first."""

    session_id: uuid.UUID | None
    worker_ids: list[uuid.UUID]
    agent: str
    project: str | None
    machine: str | None
    title: str | None
    label: str | None
    attention: str | None
    blocked_on: str | None
    attention_since: dt.datetime | None
    opened_at: dt.datetime
    heard_at: dt.datetime
    group: Group
    held: list[HeldTask] = field(default_factory=list)
    turn: Turn | None = None
    touched: list[TouchedTask] = field(default_factory=list)
    #: Touched in the last turn beyond :data:`TOUCHED_SHOWN`.
    touched_more: int = 0
    #: When the caller last marked this session's turn as seen.
    seen_at: dt.datetime | None = None
    #: The caller opened it, and its host delivers messages to it: what
    #: ``can_send`` is made of, with the caller being a person.
    opened_by_caller: bool = False
    accepts_messages: bool = False
    #: The session succeeds one a reset ended (docs/adr/0119), and no prompt
    #: has reached it yet: its launcher could not type the one that starts
    #: its first turn, so it waits for the person. Read from the turns.
    successor_waiting: bool = False
    #: The caller silenced this session: it tells them nothing while it
    #: waits. The page still shows it where it belongs.
    muted: bool = False
    #: The model reported by the session or its joined worker, when known.
    model: str | None = None
    #: The name the service declared, if it did, and who reports the session.
    agent_name: str | None = None
    reported_by: SessionReporter | None = None
    #: What the session lacks (or wake without a relay). None: not declared.
    missing_capabilities: list[HostCapability] | None = None


#: Read top to bottom, as the questions are asked. The first two are the
#: groups of the attention order a session waiting for the person falls in
#: (``services.attention``, which decides between them): it asks something,
#: or it finished and the person has not read it. ``seen``: finished, and
#: the caller has already read what it said; below the sessions at work,
#: because nothing in it is new to this person.
Group = Literal["asks_you", "finished_unseen", "working", "seen", "quiet"]
GROUPS: tuple[Group, ...] = get_args(Group)


def _group(
    attention: str | None,
    heard_at: dt.datetime,
    at: dt.datetime,
    *,
    attention_since: dt.datetime | None = None,
    answered_at: dt.datetime | None = None,
    seen_at: dt.datetime | None = None,
    asks: bool = False,
    successor_waiting: bool = False,
) -> Group:
    if attention in (Attention.YOUR_TURN.value, Attention.BLOCKED.value):
        blocked = attention == Attention.BLOCKED.value
        if not blocked and _seen_this_turn(attention_since, answered_at, seen_at):
            return "seen"
        waiting = attention_svc.session_group(
            blocked=blocked, successor_waiting=successor_waiting, asks=asks
        )
        return "asks_you" if waiting is AttentionGroup.ASKS_YOU else "finished_unseen"
    if at - heard_at > QUIET_AFTER:
        return "quiet"
    return "working"


def _seen_this_turn(
    attention_since: dt.datetime | None,
    answered_at: dt.datetime | None,
    seen_at: dt.datetime | None,
) -> bool:
    # Seen after the turn ended: the person read this turn. The turn ended
    # at the later of the two: when the session said it was the person's
    # turn, and when its answer arrived. The answer is needed too because a
    # repeated state keeps the time it was entered: a message from the page
    # answered without a tool call goes from your_turn to your_turn,
    # attention_since does not move, and a mark older than the new answer
    # would hide it.
    ended = max((t for t in (attention_since, answered_at) if t is not None), default=None)
    return seen_at is not None and ended is not None and seen_at >= ended


async def touched_in_turn(
    session: AsyncSession, *, org_id: uuid.UUID, since: dict[uuid.UUID, dt.datetime]
) -> dict[uuid.UUID, list[TouchedTask]]:
    """The tasks each session acted on since its turn began, with their
    state now, ordered for the row.

    Read from what the workers of the session wrote, closed workers
    included, and not from what they hold: moving a task into a checking
    station gives its lease back, so a session that has just delivered holds
    nothing, and "no task" was true and useless (measured by Angelo on
    2026-12-08). An act counts when it is a move, a lease taken or given
    back, a verification recorded, an escalation raised, or any other write
    attributed to the worker (an edit, a comment, an activity entry).

    Ordered: a task waiting for a person's decision first, then by how far
    along its workflow it stands (the state's ``ord``, furthest first: what
    the session delivered before what it only started), then most recent."""
    if not since:
        return {}
    workers = (
        await session.execute(
            select(AgentWorker.id, AgentWorker.session_id).where(
                AgentWorker.org_id == org_id, AgentWorker.session_id.in_(list(since))
            )
        )
    ).all()
    session_of = {w: s for w, s in workers}
    if not session_of:
        return {}
    ids = list(session_of)
    floor = min(since.values())
    touches = union_all(
        select(
            TaskMove.worker_id.label("worker_id"), TaskMove.task_id, TaskMove.moved_at.label("at")
        ).where(TaskMove.worker_id.in_(ids), TaskMove.moved_at >= floor),
        select(TaskLease.holder_worker_id, TaskLease.task_id, TaskLease.acquired_at).where(
            TaskLease.holder_worker_id.in_(ids), TaskLease.acquired_at >= floor
        ),
        select(TaskLease.holder_worker_id, TaskLease.task_id, TaskLease.released_at).where(
            TaskLease.holder_worker_id.in_(ids), TaskLease.released_at >= floor
        ),
        select(Verification.worker_id, Verification.task_id, Verification.recorded_at).where(
            Verification.worker_id.in_(ids), Verification.recorded_at >= floor
        ),
        select(TaskEscalation.worker_id, TaskEscalation.task_id, TaskEscalation.raised_at).where(
            TaskEscalation.worker_id.in_(ids), TaskEscalation.raised_at >= floor
        ),
    ).subquery()
    rows: list[tuple[uuid.UUID, uuid.UUID, dt.datetime]] = [
        (w, t, at)
        for w, t, at in (
            await session.execute(
                select(touches.c.worker_id, touches.c.task_id, func.max(touches.c.at)).group_by(
                    touches.c.worker_id, touches.c.task_id
                )
            )
        ).all()
    ]
    # Every other write a worker made on a task: an edit, a comment, an
    # entry of the activity log (docs/adr/0115). A session that only
    # rewrote a task's description touched it as much as one that moved it.
    rows += [
        (w.worker_id, w.entity_id, w.last_at)
        for w in await attribution.writes_by_workers(session, ids, floor)
        if w.kind is attribution.WrittenKind.task
    ]
    latest: dict[uuid.UUID, dict[uuid.UUID, dt.datetime]] = {}
    for worker_id, task_id, at in rows:
        sid = session_of[worker_id]
        if at < since[sid]:
            continue
        per = latest.setdefault(sid, {})
        per[task_id] = max(at, per.get(task_id, at))
    task_ids = {t for per in latest.values() for t in per}
    if not task_ids:
        return {}
    open_escalation = (
        select(literal(1))
        .where(TaskEscalation.task_id == Task.id, TaskEscalation.resolved_at.is_(None))
        .exists()
    )
    facts = {
        tid: (title, state, ord_, escalated)
        for tid, title, state, ord_, escalated in (
            await session.execute(
                select(Task.id, Task.title, WorkflowState.name, WorkflowState.ord, open_escalation)
                .join(WorkflowState, WorkflowState.id == Task.state_id)
                .where(Task.id.in_(task_ids), Task.deleted_at.is_(None))
            )
        ).all()
    }
    out: dict[uuid.UUID, list[TouchedTask]] = {}
    for sid, per in latest.items():
        known = [(tid, at) for tid, at in per.items() if tid in facts]
        known.sort(key=lambda x: (not facts[x[0]][3], -facts[x[0]][2], -x[1].timestamp()))
        out[sid] = [
            TouchedTask(
                task_id=tid,
                title=facts[tid][0],
                state=facts[tid][1],
                escalated=bool(facts[tid][3]),
                touched_at=at,
            )
            for tid, at in known
        ]
    return out


async def held_tasks(
    session: AsyncSession, worker_ids: Sequence[uuid.UUID], at: dt.datetime
) -> dict[uuid.UUID, list[HeldTask]]:
    """What each worker holds, oldest possession first, and whether each
    hold is stale: live, and nothing written on the task by its holder for
    more than :data:`STALE_HOLD_AFTER`.

    A write is what :func:`attribution.writes_by_workers` reads (an edit, a
    comment, an entry of the activity log), attributed to the holding worker:
    the credential is shared by every session, so a write of another worker
    on the same task does not count. Renewing the lease is not a write, so a
    session that only keeps extending what it holds goes stale like one
    that does nothing. Derived on read, with no column: the time it depends
    on is the reader's."""
    if not worker_ids:
        return {}
    rows = (
        await session.execute(
            select(
                TaskLease.holder_worker_id,
                Task.id,
                Task.title,
                TaskLease.acquired_at,
                TaskLease.expires_at,
            )
            .join(Task, Task.id == TaskLease.task_id)
            .where(
                TaskLease.holder_worker_id.in_(worker_ids),
                TaskLease.released_at.is_(None),
                Task.deleted_at.is_(None),
            )
            .order_by(TaskLease.acquired_at.asc())
        )
    ).all()
    if not rows:
        return {}
    holders = list({holder for holder, *_ in rows})
    floor = min(acquired_at for *_, acquired_at, _ in rows)
    last_write = {
        (w.worker_id, w.entity_id): w.last_at
        for w in await attribution.writes_by_workers(session, holders, floor)
        if w.kind is attribution.WrittenKind.task
    }
    held: dict[uuid.UUID, list[HeldTask]] = {}
    for holder, task_id, title, acquired_at, expires_at in rows:
        wrote = last_write.get((holder, task_id))
        idle_since = acquired_at if wrote is None else max(acquired_at, wrote)
        held.setdefault(holder, []).append(
            HeldTask(
                task_id=task_id,
                title=title,
                expires_at=expires_at,
                idle_since=idle_since,
                stale=expires_at > at and at - idle_since > STALE_HOLD_AFTER,
            )
        )
    return held


async def held_by_session(
    session: AsyncSession, session_id: uuid.UUID, at: dt.datetime
) -> list[HeldTask]:
    """What the workers that joined the session hold: what the session is
    working on, as a person would name it. Each worker's holds oldest
    first, as :func:`held_tasks` gives them."""
    held = await held_tasks(session, await _workers_of(session, [session_id]), at)
    return [t for ts in held.values() for t in ts]


@dataclass(frozen=True, slots=True)
class Holder:
    """Who holds a task of a project: the worker, the session it joined when
    it joined one, and the hold."""

    worker: AgentWorker
    session: AgentSession | None
    task: HeldTask


async def holders_in_project(
    session: AsyncSession,
    *,
    project_id: uuid.UUID,
    at: dt.datetime,
    except_workers: Sequence[uuid.UUID] = (),
) -> list[Holder]:
    """The live possessions of a project's tasks by the workers of other
    sessions, oldest first. A person's own possession has no worker and is
    not one."""
    rows = (
        await session.execute(
            select(TaskLease.task_id, AgentWorker, AgentSession)
            .join(AgentWorker, AgentWorker.id == TaskLease.holder_worker_id)
            .outerjoin(AgentSession, AgentSession.id == AgentWorker.session_id)
            .join(TaskTag, and_(TaskTag.task_id == TaskLease.task_id, TaskTag.tag_id == project_id))
            .where(
                TaskLease.released_at.is_(None),
                TaskLease.expires_at > at,
                AgentWorker.id.not_in(except_workers) if except_workers else true(),
            )
            .order_by(TaskLease.acquired_at, TaskLease.id)
        )
    ).all()
    held = await held_tasks(session, list({w.id for _, w, _ in rows}), at)
    of = {(w, t.task_id): t for w, tasks in held.items() for t in tasks}
    return [Holder(w, s, of[w.id, task_id]) for task_id, w, s in rows if (w.id, task_id) in of]


def _sort_key(v: SessionView) -> tuple[int, int, float]:
    # The two groups that wait for the person follow the attention order
    # (blocked first, then whoever has waited longest: services.attention).
    # Elsewhere: the sessions that report before a worker that does not (it
    # says only when it was last seen, which is the least a row can say),
    # then most recently heard first.
    rank = GROUPS.index(v.group)
    if v.group in ("asks_you", "finished_unseen"):
        _, blocked, since = attention_svc.order_key(
            AttentionGroup(v.group),
            blocked=v.attention == Attention.BLOCKED.value,
            since=v.attention_since or v.heard_at,
        )
        return (rank, blocked, since)
    silent = 1 if v.session_id is None else 0
    return (rank, silent, -v.heard_at.timestamp())


async def overview(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    limit: int = 200,
    now: dt.datetime | None = None,
) -> list[SessionView]:
    """Every open session of the workspace, and every open worker that joined
    none, with the tasks each holds, grouped and ordered for a person.

    A worker without a session is listed rather than hidden: it is a session
    of a host that does not report (another MCP client, an agent started
    before its hooks were installed), and a page that left it out would be
    tidy and wrong."""
    await require_role(session, org_id, actor_id, Role.member)
    at = now or _now()
    sessions: Sequence[AgentSession] = (
        (
            await session.execute(
                select(AgentSession)
                .where(AgentSession.org_id == org_id, AgentSession.closed_at.is_(None))
                .order_by(AgentSession.last_seen_at.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    workers: Sequence[AgentWorker] = (
        (
            await session.execute(
                select(AgentWorker)
                .where(AgentWorker.org_id == org_id, AgentWorker.closed_at.is_(None))
                .order_by(AgentWorker.opened_at.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    worker_ids = [w.id for w in workers]
    held = await held_tasks(session, worker_ids, at)

    session_ids = [s.id for s in sessions]
    turns: dict[uuid.UUID, AgentSessionExchange] = {}
    seen: dict[uuid.UUID, dt.datetime] = {}
    if session_ids:
        turns = {
            e.session_id: e
            for e in (
                await session.execute(
                    select(AgentSessionExchange).where(
                        AgentSessionExchange.session_id.in_(session_ids)
                    )
                )
            )
            .scalars()
            .all()
        }
        seen = dict(
            (
                await session.execute(
                    select(AgentSessionSeen.session_id, AgentSessionSeen.seen_at).where(
                        AgentSessionSeen.session_id.in_(session_ids),
                        AgentSessionSeen.user_id == actor_id,
                    )
                )
            )
            .tuples()
            .all()
        )
    muted: set[uuid.UUID] = set()
    if session_ids:
        muted = set(
            (
                await session.execute(
                    select(AgentSessionMute.session_id).where(
                        AgentSessionMute.session_id.in_(session_ids),
                        AgentSessionMute.user_id == actor_id,
                    )
                )
            )
            .scalars()
            .all()
        )
    touched = await touched_in_turn(
        session, org_id=org_id, since={sid: e.turn_started_at for sid, e in turns.items()}
    )

    by_session: dict[uuid.UUID, list[AgentWorker]] = {}
    orphans: list[AgentWorker] = []
    open_ids = {s.id for s in sessions}
    for w in workers:
        if w.session_id is not None and w.session_id in open_ids:
            by_session.setdefault(w.session_id, []).append(w)
        else:
            orphans.append(w)

    views: list[SessionView] = []
    for s in sessions:
        mine = by_session.get(s.id, [])
        heard = max([s.last_seen_at, *[w.last_seen_at or w.opened_at for w in mine]])
        e = turns.get(s.id)
        did = touched.get(s.id, [])
        said = excerpt(e.reply) if e is not None else None
        successor_waiting = s.succeeds_session_id is not None and e is None
        views.append(
            SessionView(
                session_id=s.id,
                worker_ids=[w.id for w in mine],
                agent=s.agent,
                project=s.project,
                machine=s.machine,
                title=s.title,
                label=next((w.label for w in mine if w.label), None),
                attention=s.attention,
                blocked_on=s.blocked_on,
                attention_since=s.attention_since,
                opened_at=s.opened_at,
                heard_at=heard,
                group=_group(
                    s.attention,
                    heard,
                    at,
                    attention_since=s.attention_since,
                    answered_at=e.reply_at if e is not None else None,
                    seen_at=seen.get(s.id),
                    asks=said is not None and said.asks,
                    successor_waiting=successor_waiting,
                ),
                held=[t for w in mine for t in held.get(w.id, [])],
                turn=None
                if e is None or said is None
                else Turn(
                    started_at=e.turn_started_at,
                    prompt=e.prompt,
                    reply=e.reply,
                    reply_at=e.reply_at,
                    excerpt=said,
                ),
                touched=did[:TOUCHED_SHOWN],
                touched_more=max(0, len(did) - TOUCHED_SHOWN),
                seen_at=seen.get(s.id),
                opened_by_caller=s.opened_by_user_id == actor_id,
                accepts_messages=s.accepts_messages,
                successor_waiting=successor_waiting,
                muted=s.id in muted,
                model=s.model or next((w.model for w in mine if w.model), None),
                agent_name=s.agent_name,
                reported_by=SessionReporter(s.reported_by),
                missing_capabilities=missing_capabilities(
                    s.capabilities,
                    reported_by=SessionReporter(s.reported_by),
                    accepts_messages=s.accepts_messages,
                ),
            )
        )
    for w in orphans:
        heard = w.last_seen_at or w.opened_at
        views.append(
            SessionView(
                session_id=None,
                worker_ids=[w.id],
                agent=UNKNOWN_SERVICE,
                project=None,
                machine=None,
                title=None,
                label=w.label,
                attention=None,
                blocked_on=None,
                attention_since=None,
                opened_at=w.opened_at,
                heard_at=heard,
                # A host that does not report is never "working" on its word:
                # what can be said is when it was last seen doing something.
                group="working" if at - heard <= QUIET_AFTER else "quiet",
                held=held.get(w.id, []),
                model=w.model,
            )
        )
    views.sort(key=_sort_key)
    return views
