"""Oggi: what waits for the person, in one read (task dae41bb8, design note
72a47a07 part 1 section 5.1, extending the aggregate view of task 766477cb).

One operation, bound by REST (GET /today), MCP (``today``) and read by the
CLI (``mycelium today``): every surface renders this answer and none
aggregates on its own, so the web page, the terminal and an agent reading on
the person's behalf cannot disagree about what comes first. The order is
``services.attention``'s, the same one the sessions page and the badge read.

The words are rendered here, from the catalog, in the language the person
chose (``users.language``): the group titles and the word that says what each
row is. The web adds only its own controls.

What the answer leaves out, and why:

- the parts the caller may not read: a credential without ``annotations:read``
  gets no comments, without ``notes:read`` no proposals or notes, without
  ``time:read`` no timer (``OpCtx.may``);
- the acts reserved to a person when the caller is not one: confirmations
  are listed to a person only, because only a person confirms
  (``decisions.pending`` is a person's read), and a row offers an action
  only when this caller can carry it out;
- the weekly review: nothing in the code says when one is due yet; task
  9f4d8d88 decides it, and its row lands in the agenda group then.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Literal

from pydantic import BaseModel, Field

from mycelium_core.i18n import MessageCode, render
from mycelium_core.models.decision_request import DecisionSubject
from mycelium_core.models.escalation import EscalationReason
from mycelium_core.models.membership import Role
from mycelium_core.operations import Kind, OpCtx, operation
from mycelium_core.operations.decisions import DecisionOut, decision_out
from mycelium_core.operations.proposals import ProposalOut, proposal_out
from mycelium_core.operations.sessions import (
    SessionCloseOut,
    SessionRowOut,
    session_closes,
    session_row,
)
from mycelium_core.services import agent_sessions as sessions_svc
from mycelium_core.services import annotations as annotations_svc
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import coordination as coordination_svc
from mycelium_core.services import decision_requests as requests_svc
from mycelium_core.services import escalations as escalations_svc
from mycelium_core.services import proposals as proposals_svc
from mycelium_core.services import time_tracking as time_svc
from mycelium_core.services import today as svc
from mycelium_core.services.attention import AttentionGroup, order_key
from mycelium_core.services.proposals import Listing
from mycelium_core.services.rbac import require_role

ATTENTION = "attention"

#: Rows shown per kind of row; the rest are counted in ``more``, whose row
#: opens the page that lists them all. Twenty, because a group longer than a
#: screen stops being read top to bottom, which is the point of the order.
SHOWN = 20

#: Rows read per kind before counting stops: ``more`` is exact below it and
#: a lower bound at it (``more_capped``).
READ_CAP = 200

#: How much of a comment a row carries. A row says what the comment asks;
#: the whole of it is in the document the row opens, at its anchor. Bounded
#: because this read reaches a model over MCP, where an unbounded body is a
#: context cost nobody chose.
COMMENT_PREVIEW = 600


def _preview(text: str | None) -> str | None:
    if text is None or len(text) <= COMMENT_PREVIEW:
        return text
    return text[: COMMENT_PREVIEW - 1] + "\u2026"


TodayKind = Literal[
    "session",
    "sessions_idle",
    "escalation",
    "person_round",
    "confirmation",
    "verify",
    "comment",
    "handoff",
    "offer",
    "assigned_task",
    "proposal",
    "work_closed",
    "appointment",
    "deadline",
]

#: What a row lets the caller do where it stands. ``open`` opens the entity
#: (a task or a note over the page, or the session); the others resolve the
#: row without leaving Oggi, each through the operation that already does it
#: (sessions.send / sessions.mark_seen, decisions.answer for an escalation
#: and a confirmation, the annotation's resolve, a task's claim
#: and decline, garden.proposals.decide, a note's archive).
TodayAction = Literal[
    "open",
    "reply",
    "mark_seen",
    "decide",
    "confirm",
    "decline",
    "resolve",
    "claim",
    "accept",
    "archive",
]


class TodayEscalation(BaseModel):
    reason: EscalationReason
    question: str = Field(description="What the person is asked.")
    decision_id: uuid.UUID = Field(description="The request that asks it (decisions.show).")


class TodayComment(BaseModel):
    """An annotation assigned to the person, and the document it sits on: a
    task description (``task_id``) or a note part (``note_id``)."""

    kind: Literal["comment", "suggestion"]
    body: str = Field(
        max_length=COMMENT_PREVIEW,
        description="The comment, cut to a preview; the whole is in the document.",
    )
    anchor_quote: str | None = None
    original_text: str | None = None
    proposed_text: str | None = None
    version: int
    doc_kind: Literal["task_description", "note_part"]
    doc_title: str | None = None


class TodayItem(BaseModel):
    kind: TodayKind
    group: AttentionGroup
    label: str = Field(description="What the row is, in the person's language.")
    title: str
    detail: str | None = Field(
        default=None, description="The line under the title: the ask, the reason, the quote."
    )
    since: dt.datetime | None = Field(
        default=None,
        description="Since when it waits (the agenda: when it starts or falls due). The order "
        "inside a group: blocked first, then the oldest.",
    )
    blocked: bool = Field(default=False, description="It cannot go on until the person acts.")
    actions: list[TodayAction]
    count: int | None = Field(default=None, description="sessions_idle: how many sessions.")
    version: int | None = Field(
        default=None,
        description="work_closed: the note's version, which its archive checks.",
    )
    task_id: uuid.UUID | None = None
    note_id: uuid.UUID | None = None
    session_id: uuid.UUID | None = None
    annotation_id: uuid.UUID | None = None
    session: SessionRowOut | None = None
    decision: DecisionOut | None = Field(
        default=None, description="confirmation: the act proposed, as a decision request."
    )
    proposal: ProposalOut | None = None
    comment: TodayComment | None = None
    escalation: TodayEscalation | None = None


class TodayMore(BaseModel):
    kind: TodayKind
    count: int
    capped: bool = Field(description="The count stopped at the read cap: at least this many.")
    label: str


class TodayGroup(BaseModel):
    key: AttentionGroup
    title: str
    items: list[TodayItem]
    more: list[TodayMore] = []


class TodayTimer(BaseModel):
    entry_id: uuid.UUID
    task_id: uuid.UUID
    task_title: str | None = None
    started_at: dt.datetime
    label: str


class TodayOut(BaseModel):
    groups: list[TodayGroup] = Field(
        description="The four groups of the attention order, always all four and in order: "
        "asks_you, addressed_to_you, finished_unseen, agenda. An empty one has no items."
    )
    asks_you: int = Field(
        description="How many rows the first group holds, those beyond the shown ones "
        "included: what the web's badge counts."
    )
    blocked: bool = Field(description="Something in the first group cannot go on at all.")
    timer: TodayTimer | None = None
    language: str = Field(description="The language the words are in (users.language).")
    empty: str = Field(description="What to say when every group is empty.")
    now: dt.datetime = Field(description="The server's clock, to measure every 'since' against.")
    closes: list[SessionCloseOut] = Field(
        default_factory=list,
        description="What became of the sessions the caller asked to close, as on sessions.list.",
    )


class TodayIn(BaseModel):
    pass


_GROUP_TITLE = {
    AttentionGroup.ASKS_YOU: MessageCode.TODAY_GROUP_ASKS_YOU,
    AttentionGroup.ADDRESSED_TO_YOU: MessageCode.TODAY_GROUP_ADDRESSED_TO_YOU,
    AttentionGroup.FINISHED_UNSEEN: MessageCode.TODAY_GROUP_FINISHED_UNSEEN,
    AttentionGroup.AGENDA: MessageCode.TODAY_GROUP_AGENDA,
}


class _Rows:
    """The rows as they are gathered, kind by kind, with the overflow of
    each kind counted rather than shown."""

    def __init__(self, language: str) -> None:
        self.language = language
        self.items: list[TodayItem] = []
        self.more: dict[tuple[AttentionGroup, TodayKind], tuple[int, bool]] = {}

    def word(self, code: MessageCode, **params: object) -> str:
        return render(code, self.language, **params)

    def add(self, rows: list[TodayItem], *, read_cap: int = READ_CAP) -> None:
        """One kind of rows, in the order its source gave: the first
        :data:`SHOWN` are rows, the rest a count."""
        self.items.extend(rows[:SHOWN])
        if len(rows) > SHOWN:
            first = rows[SHOWN]
            self.more[(first.group, first.kind)] = (len(rows) - SHOWN, len(rows) >= read_cap)


def _since(item: TodayItem) -> dt.datetime:
    return item.since or dt.datetime.max.replace(tzinfo=dt.UTC)


async def _sessions(ctx: OpCtx, rows: _Rows, *, is_person: bool, now: dt.datetime) -> None:
    views = await sessions_svc.overview(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, now=now
    )
    asking: list[TodayItem] = []
    finished: list[TodayItem] = []
    idle: list[sessions_svc.SessionView] = []
    for v in views:
        if v.group not in ("asks_you", "finished_unseen") or v.session_id is None:
            continue
        row = session_row(v, is_person=is_person)
        if v.group == "finished_unseen" and v.turn is None:
            # Open, never took a turn, asks nothing: one row for all of them
            # (design note 72a47a07 section 5.1, group 3).
            idle.append(v)
            continue
        blocked = row.attention is not None and row.attention.value == "blocked"
        if blocked:
            code = (
                MessageCode.TODAY_KIND_SESSION_PERMISSION
                if row.blocked_on is not None and row.blocked_on.value == "permission"
                else MessageCode.TODAY_KIND_SESSION_QUESTION
            )
        elif row.successor_waiting:
            code = MessageCode.TODAY_KIND_SESSION_SUCCESSOR
        elif v.group == "asks_you":
            code = MessageCode.TODAY_KIND_SESSION_ASKS
        else:
            code = MessageCode.TODAY_KIND_SESSION_FINISHED
        actions: list[TodayAction] = ["open"]
        if row.can_send:
            actions.append("reply")
        if is_person and not blocked:
            actions.append("mark_seen")
        item = TodayItem(
            kind="session",
            group=AttentionGroup(v.group),
            label=rows.word(code),
            title=v.title or v.label or v.project or v.agent_name or v.agent,
            detail=row.turn.ask if row.turn is not None else None,
            since=v.attention_since or v.heard_at,
            blocked=blocked or row.successor_waiting,
            actions=actions,
            session_id=v.session_id,
            session=row,
        )
        (asking if v.group == "asks_you" else finished).append(item)
    rows.add(asking)
    rows.add(finished)
    if idle:
        n = len(idle)
        rows.items.append(
            TodayItem(
                kind="sessions_idle",
                group=AttentionGroup.FINISHED_UNSEEN,
                label=rows.word(
                    MessageCode.TODAY_KIND_SESSIONS_IDLE_ONE
                    if n == 1
                    else MessageCode.TODAY_KIND_SESSIONS_IDLE_MANY,
                    count=n,
                ),
                title=", ".join(
                    sorted({v.project or v.title or v.agent_name or v.agent for v in idle})
                ),
                since=min(v.attention_since or v.heard_at for v in idle),
                actions=["open"],
                count=n,
            )
        )


async def _waiting_tasks(ctx: OpCtx, rows: _Rows, *, is_person: bool) -> None:
    """Escalations open on the person's tasks, and their tasks in a round
    only a person closes (``escalations.waiting_for_a_person``, owner's)."""
    found = await escalations_svc.waiting_for_a_person(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        limit=READ_CAP,
        owner_id=ctx.actor_id,
    )
    moved = await svc.last_moved(ctx.session, [t.id for t, reasons, _ in found if not reasons])
    escalated: list[TodayItem] = []
    rounds: list[TodayItem] = []
    for task, reasons, persons_round in found:
        if reasons:
            open_ = await escalations_svc.open_all(ctx.session, task_id=task.id)
            newest = max(open_, key=lambda e: e.raised_at)
            asked = await requests_svc.of_escalation(ctx.session, newest.id)
            escalated.append(
                TodayItem(
                    kind="escalation",
                    group=AttentionGroup.ASKS_YOU,
                    label=rows.word(MessageCode.TODAY_KIND_ESCALATION),
                    title=task.title,
                    detail=asked.question,
                    since=min(e.raised_at for e in open_),
                    actions=["open", "decide"] if is_person else ["open"],
                    task_id=task.id,
                    escalation=TodayEscalation(
                        reason=EscalationReason(newest.reason),
                        question=asked.question,
                        decision_id=asked.id,
                    ),
                )
            )
        elif persons_round:
            rounds.append(
                TodayItem(
                    kind="person_round",
                    group=AttentionGroup.ASKS_YOU,
                    label=rows.word(MessageCode.TODAY_KIND_PERSON_ROUND),
                    title=task.title,
                    since=moved.get(task.id, task.updated_at),
                    actions=["open"],
                    task_id=task.id,
                )
            )
    rows.add(sorted(escalated, key=_since))
    rows.add(sorted(rounds, key=_since))


async def _confirmations(ctx: OpCtx, rows: _Rows) -> None:
    pending = [
        r
        for r in await requests_svc.open_for(
            ctx.session, org_id=ctx.org_id, person_id=ctx.actor_id, limit=READ_CAP
        )
        if r.subject == DecisionSubject.act.value
    ]
    items: list[TodayItem] = []
    for c in sorted(pending, key=lambda r: r.created_at):
        out = await decision_out(ctx, c)
        items.append(
            TodayItem(
                kind="confirmation",
                group=AttentionGroup.ASKS_YOU,
                label=rows.word(MessageCode.TODAY_KIND_CONFIRMATION),
                title=out.question,
                since=c.created_at,
                actions=["open", "confirm", "decline"],
                decision=out,
            )
        )
    rows.add(items)


async def _verifying(ctx: OpCtx, rows: _Rows, who: svc.Person) -> None:
    if who.identity_id is None:
        return
    found = await svc.verifying(
        ctx.session, org_id=ctx.org_id, identity_id=who.identity_id, limit=READ_CAP
    )
    rows.add(
        [
            TodayItem(
                kind="verify",
                group=AttentionGroup.ASKS_YOU,
                label=rows.word(MessageCode.TODAY_KIND_VERIFY),
                title=t.title,
                since=at,
                actions=["open"],
                task_id=t.id,
            )
            for t, at in found
        ]
    )


async def _comments(ctx: OpCtx, rows: _Rows, who: svc.Person, *, is_person: bool) -> None:
    if who.identity_id is None:
        return
    found = await annotations_svc.list_assigned(
        ctx.session,
        org_id=ctx.org_id,
        assignee_identity_id=who.identity_id,
        limit=READ_CAP,
    )
    docs = await svc.comment_docs(ctx.session, found)
    items: list[TodayItem] = []
    for a in sorted(found, key=lambda x: x.created_at):
        doc = docs.get(a.id)
        if doc is None:
            continue
        suggestion = a.kind == "suggestion"
        items.append(
            TodayItem(
                kind="comment",
                group=AttentionGroup.ADDRESSED_TO_YOU,
                label=rows.word(
                    MessageCode.TODAY_KIND_SUGGESTION
                    if suggestion
                    else MessageCode.TODAY_KIND_COMMENT
                ),
                title=doc.title or "",
                detail=_preview(a.body or a.anchor_quote),
                since=a.created_at,
                actions=(["open", "accept", "decline"] if suggestion else ["open", "resolve"])
                if is_person
                else ["open"],
                task_id=doc.task_id,
                note_id=doc.note_id,
                annotation_id=a.id,
                comment=TodayComment(
                    kind=a.kind,
                    body=_preview(a.body) or "",
                    anchor_quote=a.anchor_quote,
                    original_text=a.original_text,
                    proposed_text=a.proposed_text,
                    version=a.version,
                    doc_kind=doc.doc_kind,
                    doc_title=doc.title,
                ),
            )
        )
    rows.add(items)


async def _handoffs_and_offers(ctx: OpCtx, rows: _Rows, *, is_person: bool) -> None:
    handoffs = await coordination_svc.handoffs_for_person(
        ctx.session, org_id=ctx.org_id, user_id=ctx.actor_id, limit=READ_CAP
    )
    rows.add(
        [
            TodayItem(
                kind="handoff",
                group=AttentionGroup.ADDRESSED_TO_YOU,
                label=rows.word(MessageCode.TODAY_KIND_HANDOFF),
                title=succ.title,
                detail=ho.message or pred.title,
                since=ho.delivered_at or ho.created_at,
                actions=["open"],
                task_id=succ.id,
            )
            for ho, pred, succ in handoffs
        ]
    )
    offers = await coordination_svc.offers_for_person(
        ctx.session, org_id=ctx.org_id, user_id=ctx.actor_id, limit=READ_CAP
    )
    rows.add(
        [
            TodayItem(
                kind="offer",
                group=AttentionGroup.ADDRESSED_TO_YOU,
                label=rows.word(MessageCode.TODAY_KIND_OFFER),
                title=t.title,
                since=t.updated_at,
                actions=["open", "claim", "decline"] if is_person else ["open"],
                task_id=t.id,
            )
            for t in offers
        ]
    )


async def _assigned(ctx: OpCtx, rows: _Rows, who: svc.Person, now: dt.datetime) -> None:
    found = await svc.assigned_recently(
        ctx.session, org_id=ctx.org_id, who=who, now=now, limit=READ_CAP
    )
    rows.add(
        [
            TodayItem(
                kind="assigned_task",
                group=AttentionGroup.ADDRESSED_TO_YOU,
                label=rows.word(MessageCode.TODAY_KIND_ASSIGNED_TASK),
                title=t.title,
                since=at,
                actions=["open"],
                task_id=t.id,
            )
            for t, at in sorted(found, key=lambda x: x[1])
        ]
    )


async def _proposals(ctx: OpCtx, rows: _Rows, *, is_person: bool) -> None:
    found, _ = await proposals_svc.list_proposals(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        listing=Listing.pending,
        limit=READ_CAP,
    )
    items: list[TodayItem] = []
    for p in sorted(found, key=lambda x: x.created_at):
        out = proposal_out(p)
        items.append(
            TodayItem(
                kind="proposal",
                group=AttentionGroup.ADDRESSED_TO_YOU,
                label=rows.word(MessageCode.TODAY_KIND_PROPOSAL),
                title=out.title or ", ".join(s.title or "" for s in out.subjects),
                detail=out.reason or out.preview,
                since=out.created_at,
                actions=["open", "accept", "decline"] if is_person else ["open"],
                note_id=out.subjects[0].note_id if out.subjects else None,
                proposal=out,
            )
        )
    rows.add(items)


async def _work_closed(ctx: OpCtx, rows: _Rows, *, is_person: bool) -> None:
    found = await svc.work_closed_notes(
        ctx.session, org_id=ctx.org_id, user_id=ctx.actor_id, limit=READ_CAP
    )
    rows.add(
        [
            TodayItem(
                kind="work_closed",
                group=AttentionGroup.FINISHED_UNSEEN,
                label=rows.word(MessageCode.TODAY_KIND_WORK_CLOSED),
                title=n.title or "",
                since=n.updated_at,
                # Archive is one of the garden's three answers to a closed
                # work (mature, archive, leave it); the other two are on the
                # note, which the row opens.
                actions=["open", "archive"] if is_person else ["open"],
                note_id=n.id,
                version=n.version,
            )
            # Oldest first, as every other kind in the group: the note that
            # has waited longest for a decision comes first.
            for n in sorted(found, key=lambda n: n.updated_at)
        ]
    )


async def _agenda(ctx: OpCtx, rows: _Rows, who: svc.Person, now: dt.datetime) -> None:
    found = await svc.agenda(ctx.session, org_id=ctx.org_id, who=who, now=now, limit=READ_CAP)
    items: list[TodayItem] = []
    for t in found:
        appointment = t.start_at is not None and t.duration_minutes is not None
        items.append(
            TodayItem(
                kind="appointment" if appointment else "deadline",
                group=AttentionGroup.AGENDA,
                label=rows.word(
                    MessageCode.TODAY_KIND_APPOINTMENT
                    if appointment
                    else MessageCode.TODAY_KIND_DEADLINE
                ),
                title=t.title,
                since=t.start_at or t.due_date,
                actions=["open"],
                task_id=t.id,
            )
        )
    rows.add(items)


async def _timer(ctx: OpCtx, rows: _Rows) -> TodayTimer | None:
    from mycelium_core.models.task import Task

    running = await time_svc.running_entries(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, user_id=ctx.actor_id
    )
    if not running:
        return None
    e = running[0]
    task = await ctx.session.get(Task, e.task_id)
    return TodayTimer(
        entry_id=e.id,
        task_id=e.task_id,
        task_title=task.title if task is not None else None,
        started_at=e.started_at,
        label=rows.word(MessageCode.TODAY_TIMER),
    )


@operation(
    "attention.today",
    domain=ATTENTION,
    kind=Kind.READ,
    access="tasks:read",
    params=TodayIn,
    result=TodayOut,
)
async def today(ctx: OpCtx, p: TodayIn) -> TodayOut:
    """What waits for the person this credential acts for, in the order they
    act on it, in four groups: asks_you (sessions blocked or ending with a
    question, escalations on their tasks, confirmations, tasks only they
    close), addressed_to_you (comments assigned to them, handoffs and offers,
    tasks assigned lately, garden proposals), finished_unseen (sessions that
    finished without asking, open sessions with no turn as one row, notes
    whose work is all closed), agenda (today's appointments and deadlines in
    their timezone). Inside a group: blocked first, then the oldest. Each row
    says what it is in the person's language and what can be done from it.
    asks_you is the count the web's badge shows. Also the running timer."""
    await require_role(ctx.session, ctx.org_id, ctx.actor_id, Role.member)
    now = dt.datetime.now(dt.UTC)
    is_person = (await caller_svc.current(ctx.session)).is_person
    who = await svc.person(ctx.session, org_id=ctx.org_id, user_id=ctx.actor_id)
    rows = _Rows(who.language)

    await _sessions(ctx, rows, is_person=is_person, now=now)
    await _waiting_tasks(ctx, rows, is_person=is_person)
    if is_person:
        await _confirmations(ctx, rows)
    await _verifying(ctx, rows, who)
    if ctx.may("annotations:read"):
        await _comments(ctx, rows, who, is_person=is_person)
    await _handoffs_and_offers(ctx, rows, is_person=is_person)
    await _assigned(ctx, rows, who, now)
    if ctx.may("notes:read"):
        await _proposals(ctx, rows, is_person=is_person)
        await _work_closed(ctx, rows, is_person=is_person)
    await _agenda(ctx, rows, who, now)
    timer = await _timer(ctx, rows) if ctx.may("time:read") else None

    groups: list[TodayGroup] = []
    for key in AttentionGroup:
        mine = [i for i in rows.items if i.group is key]
        mine.sort(key=lambda i: order_key(key, blocked=i.blocked, since=i.since or now))
        more = [
            TodayMore(
                kind=kind,
                count=n,
                capped=capped,
                label=rows.word(MessageCode.TODAY_MORE, count=f"{n}+" if capped else n),
            )
            for (group, kind), (n, capped) in rows.more.items()
            if group is key
        ]
        groups.append(
            TodayGroup(key=key, title=rows.word(_GROUP_TITLE[key]), items=mine, more=more)
        )
    first = groups[0]
    return TodayOut(
        groups=groups,
        asks_you=len(first.items) + sum(m.count for m in first.more),
        blocked=any(i.blocked for i in first.items),
        timer=timer,
        language=who.language,
        empty=rows.word(MessageCode.TODAY_EMPTY),
        now=now,
        closes=await session_closes(ctx, now),
    )
