"""Decisions that wait for a person past their deadlines, and sessions that
wait for their person (task 1aa26d26, docs/adr/0104 amendment of 13 December
2026).

Read by the worker on every workspace, from the rows everyone shares, so any
replica may run it and two replicas running it together send each message
once: every message carries a dedupe key per decision and threshold, and
``person_notify.tell`` queues one row per key and channel.

Nothing here resolves, expires or moves anything. A deadline tells the
person, and the decision stays theirs: an escalation past both thresholds is
still open, a confirmation at risk is still pending.

- An escalation open for ``escalation_at_risk_hours`` of its task's workflow
  tells the task's owner it is at risk; open for
  ``escalation_overdue_hours``, that it is late. Both go to the same person:
  Angelo decided on 13 December 2026 that a second recipient is not wanted
  (escalation 62c01b65 on task 1aa26d26).
- A request about an act (a confirmation) still open past half its life tells the person it will
  expire. Its second threshold is its expiry, which it already has.
- A session that waits for its person (``your_turn`` or ``blocked``) tells
  them once per wait of the person, when they are away, as Angelo chose on
  13 December 2026 ("andrei con il better design, non con la cosa più
  comoda", comment f114d725 on task 1aa26d26). A wait of the person runs
  from one of their acts on the session (``person_acted_at``: a prompt, a
  message from the page, seen) to the next, and is told once, with one more
  message if the session becomes ``blocked`` inside it (task 8559f395).
  What the agent does in between does not begin another: a background
  task's completion, a subagent's hand-back and a compaction each end a
  turn of the agent, and keyed on that (``attention_since``) one session
  sent 13 messages on 14 December 2026, 2 of them after a prompt of the
  person. Not at the change itself: a session reports ``your_turn`` at the
  end of every turn and ``blocked`` at every permission prompt, and the
  person at the keyboard answers most of them in seconds. "Away" is the
  best evidence the server has, in this order:

  - the host said so (``person_idle_at``: Claude Code's ``idle_prompt``,
    about a minute after a turn ends with nothing typed);
  - a session blocked for ``SESSION_BLOCKED_GRACE``: Claude Code reports a
    permission prompt only after about six seconds without typing, and says
    nothing later while it stays open, so a minute more is the same minute
    the idle signal waits;
  - a session waiting ``SESSION_WAIT_FALLBACK`` with no signal at all: a
    host that sends none, or one whose signal was lost.

  A wait the person marked seen after it began is not told: they know. A
  session they silenced is not told, and neither is a wait their level for
  the workspace leaves out (``all``, ``blocked``, ``none``).

  The message names the session by its project and machine, says what it
  asks (the task it holds, or the question of the agent's last answer) and
  links to the session's own row. The host's id, a UUID nobody can read,
  only when the session has no other name.
"""

from __future__ import annotations

import datetime as dt
import math
import uuid
from dataclasses import dataclass

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.i18n import MessageCode, render
from mycelium_core.models.agent_session import AgentSession, Attention, BlockedOn
from mycelium_core.models.agent_session_exchange import (
    AgentSessionExchange,
    AgentSessionMute,
    AgentSessionSeen,
    SessionAlertLevel,
    SessionAlertPref,
)
from mycelium_core.models.decision_request import DecisionRequest, DecisionState, OptionKind
from mycelium_core.models.escalation import TaskEscalation
from mycelium_core.models.task import Task
from mycelium_core.services import agent_sessions as sessions_svc
from mycelium_core.services import decision_requests, person_notify
from mycelium_core.services import workflow as wf
from mycelium_core.services.act_words import act_label
from mycelium_core.services.escalations import NOTIFICATION_KIND_ESCALATION
from mycelium_core.services.shown_text import IN_TITLE, quoted
from mycelium_core.session_excerpt import excerpt

#: How long a session blocked on a permission or a question waits before
#: its person is told, past the seconds the host already waited.
SESSION_BLOCKED_GRACE = dt.timedelta(minutes=1)

#: How long a session waits before its person is told when its host sent no
#: sign of whether they are there.
SESSION_WAIT_FALLBACK = dt.timedelta(minutes=5)

#: A wait older than this is not announced any more: the person has seen the
#: session since, or the worker was down, and a message about a wait of last
#: week tells them nothing they can act on.
SESSION_WAIT_HORIZON = dt.timedelta(days=1)

NOTIFICATION_KIND_DEADLINE = "decision_deadline"
NOTIFICATION_KIND_SESSION = "session_waiting"


@dataclass(frozen=True, slots=True)
class Told:
    escalations: int
    confirmations: int
    sessions: int


async def _now(session: AsyncSession) -> dt.datetime:
    # The database's clock, the one ``raised_at``, ``created_at`` and
    # ``attention_since`` were written with.
    now: dt.datetime = (await session.execute(text("SELECT now()"))).scalar_one()
    return now


async def tell_due_escalations(session: AsyncSession, *, org_id: uuid.UUID) -> int:
    """Tell the owner of each open escalation past a threshold of its
    task's workflow; return how many messages were queued now.

    Past both thresholds only the second is sent: a person told at once
    that a decision is at risk and that it is late reads one message too
    many (it happens when the worker was down across the first)."""
    now = await _now(session)
    rows = (
        await session.execute(
            select(TaskEscalation, Task.title, Task.owner_id)
            .join(Task, Task.id == TaskEscalation.task_id)
            .where(TaskEscalation.org_id == org_id, TaskEscalation.resolved_at.is_(None))
            .order_by(TaskEscalation.raised_at, TaskEscalation.id)
        )
    ).all()
    queued = 0
    for esc, title, owner_id in rows:
        workflow = await wf.effective_workflow_for_task(session, org_id, esc.task_id)
        waited = now - esc.raised_at
        if waited >= dt.timedelta(hours=workflow.escalation_overdue_hours):
            threshold, hours, code = (
                "overdue",
                workflow.escalation_overdue_hours,
                MessageCode.ESCALATION_OVERDUE_TITLE,
            )
        elif waited >= dt.timedelta(hours=workflow.escalation_at_risk_hours):
            threshold, hours, code = (
                "at_risk",
                workflow.escalation_at_risk_hours,
                MessageCode.ESCALATION_AT_RISK_TITLE,
            )
        else:
            continue
        lang = await person_notify.language_of(session, owner_id)
        queued += await person_notify.tell(
            session,
            org_id=org_id,
            person_id=owner_id,
            kind=NOTIFICATION_KIND_DEADLINE,
            title=render(code, lang, hours=hours, title=quoted(title, IN_TITLE)),
            body=person_notify.task_url(esc.task_id, org_id),
            dedupe_key=f"escalation:{esc.id}:{threshold}",
            task_id=esc.task_id,
        )
    return queued


async def tell_confirmations_at_risk(session: AsyncSession, *, org_id: uuid.UUID) -> int:
    """Tell the person of each request about an act, still open past half
    its life, that it will expire; return how many messages were queued
    now. Only a request about an act expires (migration 0097)."""
    now = await _now(session)
    rows = (
        (
            await session.execute(
                select(DecisionRequest)
                .where(
                    DecisionRequest.org_id == org_id,
                    DecisionRequest.state == DecisionState.open.value,
                    DecisionRequest.expires_at > now,
                )
                .order_by(DecisionRequest.created_at, DecisionRequest.id)
            )
        )
        .scalars()
        .all()
    )
    queued = 0
    for row in rows:
        if row.expires_at is None or now < row.created_at + (row.expires_at - row.created_at) / 2:
            continue
        act = next(o for o in row.options if o["kind"] == OptionKind.act.value)
        lang = await person_notify.language_of(session, row.person_id)
        minutes = max(1, math.ceil((row.expires_at - now).total_seconds() / 60))
        queued += await person_notify.tell(
            session,
            org_id=org_id,
            person_id=row.person_id,
            kind=NOTIFICATION_KIND_DEADLINE,
            title=render(
                MessageCode.CONFIRM_AT_RISK_TITLE,
                lang,
                summary=act_label(act["operation"], act["params"], lang),
            ),
            body="\n".join(
                [
                    *await decision_requests.act_message(session, row, lang),
                    render(
                        MessageCode.CONFIRM_AT_RISK_BODY,
                        lang,
                        minutes=minutes,
                        url=decision_requests.url(row.id, org_id),
                    ),
                ]
            ),
            dedupe_key=f"confirm:{row.id}:at_risk",
        )
    return queued


_WAITING_TEXT: dict[tuple[str, str | None], MessageCode] = {
    (Attention.YOUR_TURN.value, None): MessageCode.SESSION_WAITING_YOUR_TURN,
    (Attention.BLOCKED.value, BlockedOn.PERMISSION.value): MessageCode.SESSION_WAITING_PERMISSION,
    (Attention.BLOCKED.value, BlockedOn.QUESTION.value): MessageCode.SESSION_WAITING_QUESTION,
}


async def tell_waiting_sessions(session: AsyncSession, *, org_id: uuid.UUID) -> int:
    """Tell the person of each open session that waits for them while they
    are away, once per wait of the person, and once more if it becomes
    blocked inside it; return how many messages were queued now. The rules
    are the module's."""
    now = await _now(session)
    person = AgentSession.opened_by_user_id
    level = SessionAlertPref.level
    rows = (
        (
            await session.execute(
                select(AgentSession)
                .outerjoin(
                    AgentSessionSeen,
                    and_(
                        AgentSessionSeen.session_id == AgentSession.id,
                        AgentSessionSeen.user_id == person,
                    ),
                )
                .outerjoin(
                    AgentSessionMute,
                    and_(
                        AgentSessionMute.session_id == AgentSession.id,
                        AgentSessionMute.user_id == person,
                    ),
                )
                .outerjoin(
                    SessionAlertPref,
                    and_(
                        SessionAlertPref.org_id == AgentSession.org_id,
                        SessionAlertPref.user_id == person,
                    ),
                )
                .where(
                    AgentSession.org_id == org_id,
                    AgentSession.closed_at.is_(None),
                    AgentSession.attention_since > now - SESSION_WAIT_HORIZON,
                    # What the person chose to hear.
                    AgentSessionMute.session_id.is_(None),
                    or_(
                        level.is_(None),
                        level == SessionAlertLevel.ALL.value,
                        and_(
                            level == SessionAlertLevel.BLOCKED.value,
                            AgentSession.attention == Attention.BLOCKED.value,
                        ),
                    ),
                    # Not a wait they have already looked at.
                    or_(
                        AgentSessionSeen.seen_at.is_(None),
                        AgentSessionSeen.seen_at < AgentSession.attention_since,
                    ),
                    # Away, on the best evidence there is.
                    or_(
                        and_(
                            AgentSession.attention.in_(
                                [Attention.YOUR_TURN.value, Attention.BLOCKED.value]
                            ),
                            AgentSession.person_idle_at.is_not(None),
                        ),
                        and_(
                            AgentSession.attention == Attention.BLOCKED.value,
                            AgentSession.attention_since <= now - SESSION_BLOCKED_GRACE,
                        ),
                        and_(
                            AgentSession.attention == Attention.YOUR_TURN.value,
                            AgentSession.attention_since <= now - SESSION_WAIT_FALLBACK,
                        ),
                    ),
                )
                .order_by(AgentSession.attention_since, AgentSession.id)
            )
        )
        .scalars()
        .all()
    )
    queued = 0
    for row in rows:
        code = _WAITING_TEXT.get((row.attention, row.blocked_on))
        if code is None:
            continue
        lang = await person_notify.language_of(session, row.opened_by_user_id)
        about = await _what_it_asks(session, row, lang, now)
        body = [render(code, lang), *([about] if about else [])]
        body.append(person_notify.sessions_url(org_id, row.id))
        # The opening stands for the person's first act: a session nobody
        # has acted on yet is in its first wait.
        since = row.person_acted_at or row.opened_at
        told = "blocked" if row.attention == Attention.BLOCKED.value else "waiting"
        queued += await person_notify.tell(
            session,
            org_id=org_id,
            person_id=row.opened_by_user_id,
            kind=NOTIFICATION_KIND_SESSION,
            title=render(
                MessageCode.SESSION_WAITING_TITLE,
                lang,
                name=quoted(_session_name(row), IN_TITLE),
            ),
            body="\n\n".join(body),
            dedupe_key=f"session:{row.id}:{since.isoformat()}:{told}",
        )
    return queued


def _session_name(row: AgentSession) -> str:
    """The session as its person knows it: the name the host gave it, when
    it gave one, then project and machine. Measured on 15 December 2026,
    1,244 of 1,256 sessions had no name from the host, and the message
    showed the host's UUID; every session has a project and a machine but
    those whose host sent neither, which are named by the UUID."""
    named = " · ".join(n for n in (row.title, row.project, row.machine) if n)
    return named or row.host_ref


#: The longest "what it asks" a message carries: a phone shows about this
#: much of a notification before it has to be opened.
ABOUT_CHARS = 200


async def _what_it_asks(
    session: AsyncSession, row: AgentSession, lang: str, now: dt.datetime
) -> str | None:
    """What the session is about, in one line: the task its workers hold,
    or else the question of the agent's last answer (or its first line,
    when it asks nothing), as the sessions page shows it."""
    held = await sessions_svc.held_by_session(session, row.id, now)
    if held:
        return _clip(render(MessageCode.SESSION_WAITING_TASK, lang, title=held[0].title))
    reply = (
        await session.execute(
            select(AgentSessionExchange.reply).where(AgentSessionExchange.session_id == row.id)
        )
    ).scalar_one_or_none()
    cut = excerpt(reply)
    text = cut.ask if cut.asks and cut.ask else cut.status
    return _clip(text) if text else None


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= ABOUT_CHARS else text[: ABOUT_CHARS - 1].rstrip() + "…"


async def run(session: AsyncSession, *, org_id: uuid.UUID) -> Told:
    """Every pass of this module over one workspace."""
    return Told(
        escalations=await tell_due_escalations(session, org_id=org_id),
        confirmations=await tell_confirmations_at_risk(session, org_id=org_id),
        sessions=await tell_waiting_sessions(session, org_id=org_id),
    )


__all__ = [
    "NOTIFICATION_KIND_DEADLINE",
    "NOTIFICATION_KIND_ESCALATION",
    "NOTIFICATION_KIND_SESSION",
    "SESSION_BLOCKED_GRACE",
    "SESSION_WAIT_FALLBACK",
    "Told",
    "run",
    "tell_confirmations_at_risk",
    "tell_due_escalations",
    "tell_waiting_sessions",
]
