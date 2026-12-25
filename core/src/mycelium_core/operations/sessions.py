"""The session operations on the registry (docs/adr/0078).

Four writes an agent host makes from its hooks, through the CLI, and the one
read a person makes. The writes are REST-only: they are made by the host,
which sees the session's prompts, and never by the model inside it, which
does not; a model reporting its own attention could only say what it
believes, and the page would show that as fact. The read is on both
surfaces, so an agent can see who else is working and on what.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Self

from pydantic import AfterValidator, AwareDatetime, BaseModel, Field, model_validator

from agent_harness_adapters.vocabulary import HostCapability
from mycelium_core.errors import UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.models.agent_session import (
    MAX_SERVICE_NAME_CHARS,
    SERVICE_KEY_PATTERN,
    UNKNOWN_SERVICE,
    AgentSession,
    Attention,
    BlockedOn,
    ResetArm,
    SessionCloseReason,
    SessionReporter,
    SessionStart,
)
from mycelium_core.models.agent_session_exchange import (
    MAX_PROMPT_CHARS,
    MAX_REPLY_CHARS,
    MAX_TURN_KEY_CHARS,
    SessionAlertLevel,
)
from mycelium_core.models.agent_session_message import MAX_BODY_CHARS, MessageKind
from mycelium_core.operations import Kind, OpCtx, Target, operation
from mycelium_core.services import agent_sessions as svc
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import session_messages as messages_svc
from mycelium_core.services import session_resets as resets_svc
from mycelium_core.services import startup_context as startup_svc
from mycelium_core.services.agent_orders import no_folder
from mycelium_core.services.agent_sessions import Group
from mycelium_core.services.session_messages import Status

SESSIONS = "sessions"

_HOST_ONLY = (
    "written by an agent host's hooks, which see the session's prompts; the model inside "
    "the session does not, and its own word on whether it is blocked is not one to show "
    "a person as fact"
)


def _not_reserved(key: str) -> str:
    if key == UNKNOWN_SERVICE:
        raise ValueError(f"{UNKNOWN_SERVICE!r} names no service")
    return key


def _printable(name: str) -> str:
    # The name reaches a page and a terminal as text. A control or direction
    # character is no part of a name and could redraw what stands around it.
    if not name.isprintable():
        raise ValueError("a service's name has only printable characters")
    return name


ServiceKey = Annotated[
    str,
    Field(
        pattern=SERVICE_KEY_PATTERN,
        description="The key of the service that runs the session, as its adapter declares it "
        "(claude_code, for one). Any service may name itself: the server keeps no list.",
    ),
    AfterValidator(_not_reserved),
]


class SessionOut(BaseModel):
    id: uuid.UUID
    agent: str
    agent_name: str | None
    reported_by: SessionReporter
    project: str | None
    machine: str | None
    title: str | None
    model: str | None = None
    attention: Attention
    blocked_on: BlockedOn | None
    attention_since: dt.datetime
    opened_at: dt.datetime
    last_seen_at: dt.datetime
    closed_at: dt.datetime | None
    closed_reason: SessionCloseReason | None
    reset_arm: ResetArm | None = Field(
        default=None,
        description="The arm of the restart experiment (docs/adr/0119): A, sessions go on as "
        "now; B, the boundary rule restarts the session at a successful boundary. Null: not in "
        "the experiment.",
    )


def _out(s: AgentSession) -> SessionOut:
    return SessionOut(
        id=s.id,
        agent=s.agent,
        agent_name=s.agent_name,
        reported_by=SessionReporter(s.reported_by),
        project=s.project,
        machine=s.machine,
        title=s.title,
        model=s.model,
        attention=Attention(s.attention),
        blocked_on=BlockedOn(s.blocked_on) if s.blocked_on else None,
        attention_since=s.attention_since,
        opened_at=s.opened_at,
        last_seen_at=s.last_seen_at,
        closed_at=s.closed_at,
        closed_reason=SessionCloseReason(s.closed_reason) if s.closed_reason else None,
        reset_arm=ResetArm(s.reset_arm) if s.reset_arm else None,
    )


class SessionOpenIn(BaseModel):
    agent: ServiceKey
    agent_name: Annotated[str, AfterValidator(_printable)] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_SERVICE_NAME_CHARS,
        description="The name a person reads for the service. Left out, the one an earlier "
        "opening gave is kept; without any, its key is shown.",
    )
    capabilities: list[HostCapability] | None = Field(
        default=None,
        description="What the service can do in this session, complete: one not named is "
        "shown as missing. Left out, not declared.",
    )
    reported_by: SessionReporter = Field(
        default=SessionReporter.HOOKS,
        description="Who reports the session from now on: the host's own hooks, or the "
        "orchestrator that drives it. Said on every opening.",
    )
    host_ref: str = Field(
        min_length=1,
        max_length=128,
        description="The host's own id for the session (Claude Code's session_id). Opening "
        "again with the same one, from the same credential, returns the same session.",
    )
    project: str | None = Field(
        default=None,
        max_length=128,
        description="A name for what the session works on: the repository's directory name. "
        "Never a path.",
    )
    machine: str | None = Field(
        default=None, max_length=128, description="A name for the machine it runs on."
    )
    title: str | None = Field(
        default=None, max_length=200, description="The host's name for the session, if any."
    )
    model: str | None = Field(
        default=None,
        max_length=128,
        description="The model the session runs on, when the host's hooks report it.",
    )
    join_key: str | None = Field(
        default=None,
        max_length=128,
        description="The key a previous opening returned, if the host kept it. Kept when it "
        "matches, so the agent's context stays valid; otherwise a new one is issued.",
    )
    accepts_messages: bool = Field(
        default=False,
        description="A relay on this machine delivers the messages a person sends to the "
        "session. Said on every opening.",
    )
    succeeds: uuid.UUID | None = Field(
        default=None,
        description="The session a reset ended to start this one in its window (docs/adr/0119). "
        "Accepted only for a session this credential opened, whose last reset was decided at the "
        "end of the turn succeeds_prompt, that began no turn since, whose project is still "
        "authorized, with no successor yet; refused otherwise.",
    )
    succeeds_prompt: str | None = Field(
        default=None,
        max_length=64,
        description="With succeeds: the turn (Claude Code's prompt_id) at whose end the reset "
        "was decided, as the launcher's order named it.",
    )
    start: SessionStart | None = Field(
        default=None,
        description="Why the host started now: startup, resume, clear or compact. A resume or a "
        "compaction of a session still open keeps its attention and the time it entered it; any "
        "other start, or none said, begins as your_turn.",
    )
    person_prompts_reported: bool = Field(
        default=False,
        description="The host's reports carry person_prompt_at, when the person last prompted. "
        "Its prompts then count as the person's only through it, since a background task's "
        "notification reaches a host's prompt hook as a prompt. Said on every opening.",
    )

    @model_validator(mode="after")
    def _an_orchestrator_names_no_folder(self) -> Self:
        """The machine's folders stay on it (docs/adr/0121, amendment of
        2026-12-22, decision 4). A host's hooks send what they always have:
        their project is the directory's own name."""
        if self.reported_by is SessionReporter.ORCHESTRATOR:
            for name in (self.project, self.machine):
                if name is not None:
                    no_folder(name)
        return self


class SessionResumeOut(BaseModel):
    previous_session_id: uuid.UUID
    task_id: uuid.UUID = Field(description="The task whose work note holds the handoff.")
    retake: bool = Field(
        description="The ended session held the task: take it back with task_lease_acquire."
    )
    note_id: uuid.UUID | None = Field(description="The task's work note, when it exists.")


class SessionOpenedOut(BaseModel):
    session: SessionOut
    join_key: str = Field(
        description="Shown once. Give it to the agent inside the session, which passes it to "
        "worker_open so its worker joins this session."
    )
    resume: SessionResumeOut | None = Field(
        default=None,
        description="With succeeds: what the fresh session takes back from the one it succeeds.",
    )


@operation(
    "sessions.open",
    domain=SESSIONS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=SessionOpenIn,
    result=SessionOpenedOut,
    only="rest",
    why=_HOST_ONLY,
)
async def open_(ctx: OpCtx, p: SessionOpenIn) -> SessionOpenedOut:
    """Open the session an agent host calls ``host_ref``, or find the one
    this credential opened under it (reopening it if it was closed), and
    return it with its join key: the one presented, if it matches, else a
    new one. Its attention starts as your_turn."""
    row, key, resume = await resets_svc.open_session(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        agent=p.agent,
        agent_name=p.agent_name,
        capabilities=p.capabilities,
        reported_by=p.reported_by,
        host_ref=p.host_ref,
        project=p.project,
        machine=p.machine,
        title=p.title,
        model=p.model,
        join_key=p.join_key,
        accepts_messages=p.accepts_messages,
        succeeds=p.succeeds,
        succeeds_prompt=p.succeeds_prompt,
        start=p.start,
        person_prompts_reported=p.person_prompts_reported,
    )
    return SessionOpenedOut(
        session=_out(row),
        join_key=key,
        resume=None
        if resume is None
        else SessionResumeOut(
            previous_session_id=resume.previous_session_id,
            task_id=resume.task_id,
            retake=resume.retake,
            note_id=resume.note_id,
        ),
    )


class SessionStartContextIn(BaseModel):
    session_id: uuid.UUID | None = Field(
        default=None,
        description="A registered session, by the credential that opened it: the project is the "
        "one the session names, and a session that holds tasks is told about those.",
    )
    project: str | None = Field(
        default=None,
        max_length=128,
        description="Or a project, by id or name, for a client with no registered session.",
    )
    role: startup_svc.StartRole = Field(
        default=startup_svc.StartRole.implement,
        description="implement: the tasks to take, in the queue's order; verify: the tasks to "
        "check that the calling identity did not write.",
    )


@operation(
    "sessions.start_context",
    domain=SESSIONS,
    kind=Kind.READ,
    access="tasks:read",
    params=SessionStartContextIn,
    result=startup_svc.StartContext,
    only="rest",
    why="over MCP the same composition is whoami's, given a project and a role: a second tool "
    "for it would be one more thing to choose at the start",
)
async def start_context(ctx: OpCtx, p: SessionStartContextIn) -> startup_svc.StartContext:
    """What a session is told at its start: its tasks with their context,
    what waits for a person and who holds what, within a budget, naming what
    was left out. Takes nothing and consumes nothing."""
    if p.session_id is not None and p.project is None:
        return await startup_svc.for_session(
            ctx.session,
            org_id=ctx.org_id,
            actor_id=ctx.actor_id,
            session_id=p.session_id,
            role=p.role,
            scopes=ctx.scope,
        )
    if p.project is not None and p.session_id is None:
        return await startup_svc.for_project(
            ctx.session,
            org_id=ctx.org_id,
            actor_id=ctx.actor_id,
            project=p.project,
            role=p.role,
            scopes=ctx.scope,
        )
    raise UnprocessableError(MessageCode.STARTUP_SUBJECT_REQUIRED)


def _in_utc(value: dt.datetime) -> dt.datetime:
    try:
        return value.astimezone(dt.UTC)
    except OverflowError as e:
        raise ValueError("the time has no equivalent in UTC") from e


#: A time a host sends. One with no timezone names no instant, so it cannot be
#: compared with the server's clock, and is refused rather than guessed.
_Instant = Annotated[AwareDatetime, AfterValidator(_in_utc)]


class SessionReportIn(BaseModel):
    session_id: uuid.UUID
    attention: Attention = Field(
        description="working; blocked (a prompt is open and it cannot go on); your_turn (it "
        "finished and waits for the next instruction)."
    )
    blocked_on: BlockedOn | None = Field(
        default=None, description="With blocked, and only with it: permission or question."
    )
    title: str | None = Field(default=None, max_length=200)
    model: str | None = Field(
        default=None,
        max_length=128,
        description="The model the session runs on, when the host reports it.",
    )
    prompt: str | None = Field(
        default=None,
        max_length=MAX_PROMPT_CHARS,
        description="The person's prompt that begins a turn, sent with working. Replaces the "
        "session's last exchange. The host redacts the secrets it recognises before sending it, "
        "and the server redacts it again with the same rules before storing it.",
    )
    reply: str | None = Field(
        default=None,
        max_length=MAX_REPLY_CHARS,
        description="The agent's answer that ends the turn, sent with your_turn. Redacted "
        "like the prompt. Stored only under the turn it ends: with turn, when it names the turn "
        "the row shows; without, when exactly one turn without a key is open.",
    )
    turn: str | None = Field(
        default=None,
        max_length=MAX_TURN_KEY_CHARS,
        description="The turn this report belongs to, named by the host: the same key with the "
        "prompt that begins it and with the your_turn and the answer that end it (Claude Code's "
        "prompt_id). A your_turn naming another turn than the row's is the late end of an "
        "earlier one: its answer and its attention are dropped. Without it, every end closes "
        "the turns open since the last one, and is dropped the same way when two are open; a "
        "message delivered from the page and the host's prompt with the same text are one turn.",
    )
    person_idle: bool = Field(
        default=False,
        description="With your_turn or blocked: the person has not touched the session since "
        "it began waiting (Claude Code's idle notification). Kept until the attention changes; "
        "it is what tells the person, when they are away, that the session waits for them.",
    )
    person_prompt_at: _Instant | None = Field(
        default=None,
        description="When the person last prompted in the session, as the host's own record "
        "shows it. An act of the person: what the session asks after it is a new wait, told "
        "once. A time ahead of the server's clock counts as now.",
    )


@operation(
    "sessions.report",
    domain=SESSIONS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=SessionReportIn,
    result=SessionOut,
    only="rest",
    why=_HOST_ONLY,
)
async def report(ctx: OpCtx, p: SessionReportIn) -> SessionOut:
    """Record whether a session needs its person now. Only the credential
    that opened the session may report on it. Repeating the state it is
    already in keeps the time it entered it."""
    row = await svc.report(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        session_id=p.session_id,
        attention=p.attention,
        blocked_on=p.blocked_on,
        title=p.title,
        model=p.model,
        prompt=p.prompt,
        reply=p.reply,
        turn=p.turn,
        person_idle=p.person_idle,
        person_prompt_at=p.person_prompt_at,
    )
    return _out(row)


class SessionReconcileIn(BaseModel):
    agent: ServiceKey
    machine: str = Field(min_length=1, max_length=128)
    reported_by: SessionReporter = Field(
        default=SessionReporter.HOOKS,
        description="Whose list this is. Only the sessions this one reports are confirmed or "
        "closed.",
    )
    alive: list[str] = Field(
        max_length=1000,
        description="The host ids of every session the host lists as alive on this machine.",
    )


class SessionReconcileOut(BaseModel):
    confirmed: list[uuid.UUID]
    closed: list[uuid.UUID]


@operation(
    "sessions.reconcile",
    domain=SESSIONS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=SessionReconcileIn,
    result=SessionReconcileOut,
    only="rest",
    why=_HOST_ONLY,
)
async def reconcile(ctx: OpCtx, p: SessionReconcileIn) -> SessionReconcileOut:
    """Say which sessions are alive on a machine: the open sessions this
    credential opened there are confirmed if listed and closed as gone if
    not. A session heard from in the last two minutes is never closed."""
    r = await svc.reconcile(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        agent=p.agent,
        machine=p.machine,
        alive=p.alive,
        reported_by=p.reported_by,
    )
    return SessionReconcileOut(confirmed=r.confirmed, closed=r.closed)


class SessionCloseIn(BaseModel):
    session_id: uuid.UUID


@operation(
    "sessions.close",
    domain=SESSIONS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=SessionCloseIn,
    result=SessionOut,
    only="rest",
    why=_HOST_ONLY,
)
async def close(ctx: OpCtx, p: SessionCloseIn) -> SessionOut:
    """The host says the session ended. Its workers, and what they hold,
    are left to their own close and deadlines."""
    row = await svc.close_session(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, session_id=p.session_id
    )
    return _out(row)


class HeldTaskOut(BaseModel):
    task_id: uuid.UUID
    title: str
    expires_at: dt.datetime
    idle_since: dt.datetime = Field(
        description="Since when the holder has written nothing on the task: its last write "
        "there, or the taking of the possession when it wrote nothing since."
    )
    stale: bool = Field(
        description="A live possession with no write of its holder on the task for more than "
        "stale_hold_after_seconds: the session may be reporting and still not working on it."
    )


class TouchedTaskOut(BaseModel):
    task_id: uuid.UUID
    title: str
    state: str = Field(description="The task's workflow state now.")
    escalated: bool = Field(description="An escalation on it waits for a person's decision.")
    touched_at: dt.datetime


class TurnOut(BaseModel):
    started_at: dt.datetime = Field(description="When the last prompt reached the session.")
    prompt: str | None = Field(
        description="The person's last prompt, typed in the session or written on this page, "
        "with the secrets the server recognises redacted before it was stored."
    )
    reply: str | None = Field(
        description="The agent's last answer, whole, redacted as the prompt is. Null while the "
        "turn is running."
    )
    reply_at: dt.datetime | None
    status: str | None = Field(description="The answer's first line: where things stand.")
    ask: str | None = Field(
        description="The paragraph of the answer's last question, or its last paragraph when "
        "it asks nothing. Null when it would repeat the status."
    )
    asks: bool = Field(description="Whether ask is a question.")


class SessionRowOut(BaseModel):
    session_id: uuid.UUID | None = Field(
        description="None for a worker that joined no session: a host that does not report."
    )
    worker_ids: list[uuid.UUID]
    agent: str = Field(
        description="The key of the service that runs the session; unknown for a worker that "
        "joined none."
    )
    agent_name: str | None = Field(
        default=None,
        description="The name the service declared, as plain text. None: show the key.",
    )
    reported_by: SessionReporter | None = Field(
        default=None, description="Who reports the session. None for a worker that joined none."
    )
    project: str | None
    machine: str | None
    title: str | None
    label: str | None = Field(description="What the session's worker calls itself, if anything.")
    model: str | None = Field(
        default=None,
        description="The model the session or its joined worker runs on, when known.",
    )
    missing_capabilities: list[HostCapability] | None = Field(
        default=None,
        description="Capabilities absent on this session (for example wake when no relay "
        "delivers messages to it), of those that apply to who reports it. None: the service "
        "declared none, so what it lacks is not known.",
    )
    attention: Attention | None
    blocked_on: BlockedOn | None
    attention_since: dt.datetime | None
    opened_at: dt.datetime
    heard_at: dt.datetime = Field(
        description="The last time the session or one of its workers was heard from."
    )
    group: Group = Field(
        description="The attention order's groups for a session waiting for the person: "
        "asks_you (blocked, a successor no prompt reached, or a turn that ended with a "
        "question) and finished_unseen (a turn that ended without one, not yet seen by the "
        "caller); then working, seen (finished, and the caller marked its last turn "
        "seen), quiet (said it was working and has not been heard from for "
        "quiet_after_seconds)."
    )
    held: list[HeldTaskOut]
    turn: TurnOut | None = Field(
        description="The last exchange: only the last, overwritten at every turn and deleted "
        "when the session closes."
    )
    touched: list[TouchedTaskOut] = Field(
        description="Tasks the session acted on in its last turn, with their state now, held "
        "or not: a task delivered to a checking station is no longer held."
    )
    touched_more: int = Field(description="Touched in the last turn beyond those listed.")
    seen_at: dt.datetime | None = Field(
        description="When the caller last marked this session's turn seen."
    )
    can_send: bool = Field(
        description="The caller is a person, opened this session, and its machine delivers "
        "messages to it: sessions.send and sessions.request_close will accept it."
    )
    successor_waiting: bool = Field(
        default=False,
        description="The session succeeds one the restart experiment cleared (docs/adr/0119) "
        "and no prompt has reached it yet: the launcher could not type the prompt that starts "
        "its first turn, so it waits for the person.",
    )
    muted: bool = Field(
        default=False,
        description="The caller silenced this session (sessions.mute): it tells them nothing "
        "while it waits. Where it is listed does not change.",
    )


class SessionCounts(BaseModel):
    asks_you: int = Field(
        description="Sessions in the first group of the attention order: blocked, or whose "
        "turn ended with a question. What the web's badge counts, with the other rows of "
        "that group (attention.today)."
    )
    finished_unseen: int = Field(
        description="Sessions whose turn ended without a question, not read yet."
    )
    working: int
    seen: int
    quiet: int


class FreedTaskOut(BaseModel):
    task_id: uuid.UUID
    title: str


class SessionCloseOut(BaseModel):
    """What became of a close the caller asked for."""

    session_id: uuid.UUID
    agent: str
    agent_name: str | None
    project: str | None
    machine: str | None
    title: str | None
    label: str | None
    asked_at: dt.datetime
    status: Status = Field(
        description="Of the request, as on a message; the session itself is closed when "
        "closed_at is set."
    )
    status_since: dt.datetime
    failure: str | None
    closed_at: dt.datetime | None
    freed: list[FreedTaskOut] = Field(
        description="What its agents held when the close was asked and hold no more."
    )
    held: list[HeldTaskOut] = Field(description="What they still hold.")


class SessionsPage(BaseModel):
    sessions: list[SessionRowOut] = Field(description="Ordered: who needs the person first.")
    counts: SessionCounts
    quiet_after_seconds: int
    stale_hold_after_seconds: int
    now: dt.datetime = Field(description="The server's clock, to measure every 'since' against.")
    alerts: SessionAlertLevel = Field(
        default=SessionAlertLevel.ALL,
        description="Which waiting sessions of this workspace are told to the caller "
        "(sessions.set_alerts): all, blocked (only those that cannot go on) or none.",
    )
    closes: list[SessionCloseOut] = Field(
        default_factory=list,
        description="The closes the caller asked for, a person only: each until its session "
        "closes, and for fifteen minutes after it closed or could not be closed.",
    )


class SessionsListIn(BaseModel):
    limit: int = Field(default=200, ge=1, le=500)


def _held_out(t: svc.HeldTask) -> HeldTaskOut:
    return HeldTaskOut(
        task_id=t.task_id,
        title=t.title,
        expires_at=t.expires_at,
        idle_since=t.idle_since,
        stale=t.stale,
    )


def _close_out(c: messages_svc.CloseView) -> SessionCloseOut:
    s = c.session
    return SessionCloseOut(
        session_id=s.id,
        agent=s.agent,
        agent_name=s.agent_name,
        project=s.project,
        machine=s.machine,
        title=s.title,
        label=c.label,
        asked_at=c.asked_at,
        status=c.status,
        status_since=c.status_since,
        failure=c.failure,
        closed_at=c.closed_at,
        freed=[FreedTaskOut(task_id=t.task_id, title=t.title) for t in c.freed],
        held=[_held_out(t) for t in c.held],
    )


async def session_closes(ctx: OpCtx, now: dt.datetime) -> list[SessionCloseOut]:
    """Read with the rows by every surface that shows them (``sessions.list``,
    ``attention.today``), so that a row that went and what became of it come
    in one answer."""
    return [
        _close_out(c)
        for c in await messages_svc.closes(
            ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, now=now
        )
    ]


def session_row(v: svc.SessionView, *, is_person: bool) -> SessionRowOut:
    """One row of the sessions page, the shape every surface that shows a
    session reads (``sessions.list``, ``attention.today``)."""
    return SessionRowOut(
        session_id=v.session_id,
        worker_ids=v.worker_ids,
        agent=v.agent,
        agent_name=v.agent_name,
        reported_by=v.reported_by,
        project=v.project,
        machine=v.machine,
        title=v.title,
        label=v.label,
        model=v.model,
        missing_capabilities=v.missing_capabilities,
        attention=Attention(v.attention) if v.attention else None,
        blocked_on=BlockedOn(v.blocked_on) if v.blocked_on else None,
        attention_since=v.attention_since,
        opened_at=v.opened_at,
        heard_at=v.heard_at,
        group=v.group,
        held=[_held_out(t) for t in v.held],
        turn=None
        if v.turn is None
        else TurnOut(
            started_at=v.turn.started_at,
            prompt=v.turn.prompt,
            reply=v.turn.reply,
            reply_at=v.turn.reply_at,
            status=v.turn.excerpt.status,
            ask=v.turn.excerpt.ask,
            asks=v.turn.excerpt.asks,
        ),
        touched=[
            TouchedTaskOut(
                task_id=t.task_id,
                title=t.title,
                state=t.state,
                escalated=t.escalated,
                touched_at=t.touched_at,
            )
            for t in v.touched
        ],
        touched_more=v.touched_more,
        seen_at=v.seen_at,
        can_send=is_person and v.opened_by_caller and v.accepts_messages,
        successor_waiting=v.successor_waiting,
        muted=v.muted,
    )


@operation(
    "sessions.list",
    domain=SESSIONS,
    kind=Kind.READ,
    access="tasks:read",
    params=SessionsListIn,
    result=SessionsPage,
)
async def list_(ctx: OpCtx, p: SessionsListIn) -> SessionsPage:
    """The sessions open in this workspace, who needs the person first: each
    with its project, machine, whether it waits for them and since when, and
    the tasks it holds. Workers that joined no session are listed too, as
    sessions of an unknown host."""
    now = dt.datetime.now(dt.UTC)
    is_person = (await caller_svc.current(ctx.session)).is_person
    views = await svc.overview(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, limit=p.limit, now=now
    )
    rows = [session_row(v, is_person=is_person) for v in views]
    counts = SessionCounts(
        asks_you=sum(1 for r in rows if r.group == "asks_you"),
        finished_unseen=sum(1 for r in rows if r.group == "finished_unseen"),
        working=sum(1 for r in rows if r.group == "working"),
        seen=sum(1 for r in rows if r.group == "seen"),
        quiet=sum(1 for r in rows if r.group == "quiet"),
    )
    return SessionsPage(
        sessions=rows,
        counts=counts,
        quiet_after_seconds=int(svc.QUIET_AFTER.total_seconds()),
        stale_hold_after_seconds=int(svc.STALE_HOLD_AFTER.total_seconds()),
        now=now,
        alerts=await svc.alert_level(ctx.session, org_id=ctx.org_id, user_id=ctx.actor_id),
        closes=await session_closes(ctx, now),
    )


# ---------------------------------------------------------------------------
# Messages a person sends to a session (docs/adr/0079).
# ---------------------------------------------------------------------------

_PERSON_ONLY = (
    "a message reaches a session with local tools, so only a person sends one, and only "
    "the person who wrote them reads them; no model has a part in this path"
)

_RELAY_ONLY = (
    "made by the relay on the session's machine, with the credential that opened the "
    "session; a model has no part in delivering a message"
)


class SessionMessageOut(BaseModel):
    id: uuid.UUID
    session_id: uuid.UUID
    kind: MessageKind = Field(description="text, or close: a request to end the session.")
    body: str
    status: Status = Field(
        description="queued; claimed (its relay took it); uncertain (claimed over two minutes "
        "ago with no outcome: it may not have arrived); delivered (written into the session); "
        "failed; not_delivered (its session closed first). Nothing is sent again on its own."
    )
    status_since: dt.datetime
    created_at: dt.datetime
    failure: str | None


def _message_out(m: messages_svc.MessageView) -> SessionMessageOut:
    return SessionMessageOut(
        id=m.id,
        session_id=m.session_id,
        kind=m.kind,
        body=m.body,
        status=m.status,
        status_since=m.status_since,
        created_at=m.created_at,
        failure=m.failure,
    )


class SessionSendIn(BaseModel):
    session_id: uuid.UUID
    body: str = Field(
        description=f"The instruction, 1 to {MAX_BODY_CHARS} characters once trimmed: checked "
        "by the service, so a refusal carries its own code."
    )


@operation(
    "sessions.send",
    domain=SESSIONS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=SessionSendIn,
    result=SessionMessageOut,
    only="rest",
    why=_PERSON_ONLY,
)
async def send(ctx: OpCtx, p: SessionSendIn) -> SessionMessageOut:
    """Send a message to an open session you opened, for its relay to
    deliver. Delivered at most once: a message that may not have arrived is
    shown as such, never sent again."""
    return _message_out(
        await messages_svc.send(
            ctx.session,
            org_id=ctx.org_id,
            actor_id=ctx.actor_id,
            session_id=p.session_id,
            body=p.body,
        )
    )


class SessionMessagesIn(BaseModel):
    pass


class SessionMessagesOut(BaseModel):
    messages: list[SessionMessageOut] = Field(
        description="Your latest messages to each open session you opened, newest first."
    )


@operation(
    "sessions.messages",
    domain=SESSIONS,
    kind=Kind.READ,
    access="tasks:read",
    params=SessionMessagesIn,
    result=SessionMessagesOut,
    only="rest",
    why=_PERSON_ONLY,
)
async def messages(ctx: OpCtx, p: SessionMessagesIn) -> SessionMessagesOut:
    """Your latest messages to your open sessions, with what became of each."""
    views = await messages_svc.mine(ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id)
    return SessionMessagesOut(messages=[_message_out(m) for m in views])


class SessionMessageClaimIn(BaseModel):
    session_id: uuid.UUID
    kinds: list[MessageKind] = Field(
        default_factory=lambda: [MessageKind.TEXT],
        max_length=len(MessageKind),
        description="The kinds this relay carries out. A relay that cannot end its session's "
        "process leaves close out, and is never given one.",
    )


class SessionMessageClaimedBody(BaseModel):
    id: uuid.UUID
    kind: MessageKind = Field(
        description="text: write it into the session. close: end the session's process, "
        "write nothing, and report delivered once it is gone."
    )
    text: str = Field(
        description="Write it into the session whole: it names its sender. Empty for close."
    )


class SessionMessageClaimedOut(BaseModel):
    message: SessionMessageClaimedBody | None = Field(
        description="The message to deliver now, or null when none is queued."
    )


@operation(
    "sessions.messages_claim",
    domain=SESSIONS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=SessionMessageClaimIn,
    result=SessionMessageClaimedOut,
    only="rest",
    why=_RELAY_ONLY,
)
async def messages_claim(ctx: OpCtx, p: SessionMessageClaimIn) -> SessionMessageClaimedOut:
    """Take the oldest queued message of a session this credential opened.
    Report what became of it with sessions.message_outcome."""
    claimed = await messages_svc.claim(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        session_id=p.session_id,
        kinds=frozenset(p.kinds),
    )
    return SessionMessageClaimedOut(
        message=None
        if claimed is None
        else SessionMessageClaimedBody(id=claimed.id, kind=claimed.kind, text=claimed.text)
    )


class SessionMessageOutcomeIn(BaseModel):
    message_id: uuid.UUID
    delivered: bool = Field(description="Written into the session without an error.")
    failure: str | None = Field(
        default=None,
        max_length=300,
        description="Why it could not be written, when it was not. From an orchestrator: "
        "service_failed, session_gone or still_running, and no words.",
    )


@operation(
    "sessions.message_outcome",
    domain=SESSIONS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=SessionMessageOutcomeIn,
    result=SessionMessageOut,
    only="rest",
    why=_RELAY_ONLY,
)
async def message_outcome(ctx: OpCtx, p: SessionMessageOutcomeIn) -> SessionMessageOut:
    """Say what became of a claimed message. Only the first outcome counts;
    a repeat answers the one stored. A text delivered becomes the prompt of
    the session's turn; a close delivered closes the session and frees what
    its agents held."""
    return _message_out(
        await messages_svc.record_outcome(
            ctx.session,
            org_id=ctx.org_id,
            actor_id=ctx.actor_id,
            message_id=p.message_id,
            delivered=p.delivered,
            failure=p.failure,
        )
    )


class SessionRequestCloseIn(BaseModel):
    session_id: uuid.UUID


@operation(
    "sessions.request_close",
    domain=SESSIONS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=SessionRequestCloseIn,
    result=SessionMessageOut,
    only="rest",
    why=_PERSON_ONLY,
)
async def request_close(ctx: OpCtx, p: SessionRequestCloseIn) -> SessionMessageOut:
    """Ask an open session you opened to end. Its relay ends the session's
    process; the server then closes the session and frees the tasks its
    agents held. A request already waiting is returned, not doubled."""
    return _message_out(
        await messages_svc.request_close(
            ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, session_id=p.session_id
        )
    )


_SEEN_PERSON_ONLY = (
    "it decides which sessions the person is told need them; an agent that could mark them "
    "seen could empty that group"
)


class SessionSeenIn(BaseModel):
    session_id: uuid.UUID


class SessionSeenOut(BaseModel):
    session_id: uuid.UUID
    seen_at: dt.datetime


@operation(
    "sessions.mark_seen",
    domain=SESSIONS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=SessionSeenIn,
    result=SessionSeenOut,
    only="rest",
    why=_SEEN_PERSON_ONLY,
)
async def mark_seen(ctx: OpCtx, p: SessionSeenIn) -> SessionSeenOut:
    """Mark a session's last turn as seen by you. A finished session leaves
    the group that waits for you until its next turn ends; it stays open."""
    at = await svc.mark_seen(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, session_id=p.session_id
    )
    return SessionSeenOut(session_id=p.session_id, seen_at=at)


class SessionMuteIn(BaseModel):
    session_id: uuid.UUID
    muted: bool = Field(default=True, description="False lifts it.")


class SessionMuteOut(BaseModel):
    session_id: uuid.UUID
    muted: bool


@operation(
    "sessions.mute",
    domain=SESSIONS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=SessionMuteIn,
    result=SessionMuteOut,
    targets=(Target("agent_sessions", "session_id"),),
)
async def mute(ctx: OpCtx, p: SessionMuteIn) -> SessionMuteOut:
    """Silence an open session for you, or lift it: while silenced it tells
    you nothing when it waits for you, and the page still lists it where it
    belongs. The silence ends when the session closes. Yours to decide: over
    MCP it is a proposal you confirm."""
    muted = await svc.set_muted(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        session_id=p.session_id,
        muted=p.muted,
    )
    return SessionMuteOut(session_id=p.session_id, muted=muted)


class SessionAlertsIn(BaseModel):
    level: SessionAlertLevel = Field(
        description="all: every session that waits for you; blocked: only those that cannot go "
        "on without you (a permission or a question); none: no session is told to you."
    )


class SessionAlertsOut(BaseModel):
    level: SessionAlertLevel


@operation(
    "sessions.set_alerts",
    domain=SESSIONS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=SessionAlertsIn,
    result=SessionAlertsOut,
    # The caller's own preference: a row it creates or rewrites, no object
    # of anyone else's.
    targets=(),
)
async def set_alerts(ctx: OpCtx, p: SessionAlertsIn) -> SessionAlertsOut:
    """Choose which of this workspace's sessions tell you when they wait for
    you and you are away. The page lists them all whatever you choose.
    Yours to decide: over MCP it is a proposal you confirm."""
    level = await svc.set_alert_level(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, level=p.level
    )
    return SessionAlertsOut(level=level)


# ---------------------------------------------------------------------------
# The boundary rule (docs/adr/0119)
# ---------------------------------------------------------------------------

_RESET_PERSON_ONLY = (
    "it lets a rule end the person's sessions and free what their agents held; the CLI's "
    "token is readable by every process of the user, so a model with a shell could "
    "otherwise authorize itself"
)


class SessionResetProjectIn(BaseModel):
    project: str = Field(
        min_length=1,
        max_length=128,
        description="The project's name as the hooks send it: the repository's directory name.",
    )


class SessionResetProjectsOut(BaseModel):
    projects: list[str] = Field(
        description="The projects where the boundary rule may restart the sessions you open."
    )


class SessionResetProjectsIn(BaseModel):
    pass


@operation(
    "sessions.reset_projects",
    domain=SESSIONS,
    kind=Kind.READ,
    access="tasks:read",
    params=SessionResetProjectsIn,
    result=SessionResetProjectsOut,
    only="rest",
    why=_RESET_PERSON_ONLY,
)
async def reset_projects(ctx: OpCtx, p: SessionResetProjectsIn) -> SessionResetProjectsOut:
    """The projects where you let the boundary rule restart your sessions."""
    return SessionResetProjectsOut(
        projects=await resets_svc.projects(ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id)
    )


@operation(
    "sessions.reset_authorize",
    domain=SESSIONS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=SessionResetProjectIn,
    result=SessionResetProjectsOut,
    only="rest",
    why=_RESET_PERSON_ONLY,
)
async def reset_authorize(ctx: OpCtx, p: SessionResetProjectIn) -> SessionResetProjectsOut:
    """Let the boundary rule restart the sessions you open in a project, at a
    successful boundary and once their handoff is written. Half of them,
    drawn by the server, are left as they are, for comparison."""
    return SessionResetProjectsOut(
        projects=await resets_svc.authorize(
            ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, project=p.project
        )
    )


@operation(
    "sessions.reset_revoke",
    domain=SESSIONS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=SessionResetProjectIn,
    result=SessionResetProjectsOut,
    only="rest",
    why=_RESET_PERSON_ONLY,
)
async def reset_revoke(ctx: OpCtx, p: SessionResetProjectIn) -> SessionResetProjectsOut:
    """Stop the boundary rule in a project. A reset decided and not yet
    carried out accepts no successor."""
    return SessionResetProjectsOut(
        projects=await resets_svc.revoke(
            ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, project=p.project
        )
    )


class SessionResetDecisionIn(BaseModel):
    session_id: uuid.UUID
    prompt_id: str = Field(
        min_length=1,
        max_length=64,
        description="The turn that is ending: Claude Code's prompt_id of its Stop.",
    )
    head_moved: bool = Field(
        description="HEAD's reflog in the session's directory moved during the turn."
    )
    failed: bool = Field(
        description="A tool result or an API call failed during the turn, read from its transcript."
    )
    turn_started: dt.datetime | None = Field(
        default=None,
        description="When the turn began, read from its transcript on the machine's clock. Kept "
        "with a reset for the launcher, which voids the order if the person submitted a line "
        "after it. Without it, the server's own record of the turn.",
    )


class SessionResetDecisionOut(BaseModel):
    action: resets_svc.DecisionAction = Field(
        description="write_handoff: block the end of the turn and ask for the handoff on the "
        "task's work note. reset: let the turn end, and order the session's launcher to type "
        "/clear once it has; the reset is recorded against this turn. none: let the turn end."
    )
    reason: resets_svc.DecisionReason | None = Field(description="Why nothing was done.")
    task_id: uuid.UUID | None
    held: bool = Field(description="The session holds the task: its successor takes it back.")
    note_id: uuid.UUID | None = Field(description="The task's work note, when it exists.")
    order_token: str | None = Field(
        default=None,
        description="With a reset just decided: the single-use token the launcher redeems "
        "(sessions.reset_redeem) before typing /clear. Absent when the same turn is asked again.",
    )


@operation(
    "sessions.reset_decision",
    domain=SESSIONS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=SessionResetDecisionIn,
    result=SessionResetDecisionOut,
    only="rest",
    why=_HOST_ONLY,
)
async def reset_decision(ctx: OpCtx, p: SessionResetDecisionIn) -> SessionResetDecisionOut:
    """At the end of a turn of a session in arm B of an authorized project,
    decided before the turn ends: open a boundary and ask for the handoff,
    or, once a worker of the session has written it on the task's work note,
    reset, recorded against this turn. Only the credential that opened the
    session may ask."""
    decision = await resets_svc.decide(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        session_id=p.session_id,
        prompt_id=p.prompt_id,
        head_moved=p.head_moved,
        failed=p.failed,
        turn_started=p.turn_started,
    )
    return SessionResetDecisionOut(
        action=decision.action,
        reason=decision.reason,
        task_id=decision.task_id,
        held=decision.held,
        note_id=decision.note_id,
        order_token=decision.order_token,
    )


class SessionResetRedeemIn(BaseModel):
    session_id: uuid.UUID
    prompt_id: str = Field(
        min_length=1, max_length=64, description="The turn the reset was decided at."
    )
    token: str = Field(
        min_length=1,
        max_length=128,
        description="The single-use token sessions.reset_decision answered the reset with.",
    )


class SessionResetRedeemOut(BaseModel):
    host_ref: str = Field(
        description="The host's id of the conversation the reset is for: the launcher types "
        "/clear only into that one."
    )
    turn_started: dt.datetime = Field(
        description="When the reset's turn began: a line the person submitted after it voids "
        "the order."
    )


@operation(
    "sessions.reset_redeem",
    domain=SESSIONS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=SessionResetRedeemIn,
    result=SessionResetRedeemOut,
    only="rest",
    why=_HOST_ONLY,
)
async def reset_redeem(ctx: OpCtx, p: SessionResetRedeemIn) -> SessionResetRedeemOut:
    """Right before the launcher types /clear: carry out a decided reset's
    order, once. Refused unless a reset of this session was decided at this
    turn with this token, its order is not yet redeemed, the project is
    still authorized and the session has not gone on. Only the credential
    that opened the session may redeem."""
    done = await resets_svc.redeem(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        session_id=p.session_id,
        prompt_id=p.prompt_id,
        token=p.token,
    )
    return SessionResetRedeemOut(host_ref=done.host_ref, turn_started=done.turn_started)
