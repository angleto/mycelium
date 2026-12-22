"""What a person decides, on the registry (ADR-0068, migration 0097, task
564847f4, docs/adr/0122).

A request is written by the operation that asks: an escalation
(``tasks.escalate``, a send-back in ``tasks.set_state``, the server's own
thresholds) or an act reserved to a person proposed over MCP (``op_tools``).
What is declared here is the rest: the person's list of what waits for
them, the reading of one request, and their answer, all REST-only and
reserved to a person; the asker's reading of where its request stands, and
its revision, MCP-only.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.models.decision_request import (
    DecisionRequest,
    DecisionSubject,
    OptionKind,
)
from mycelium_core.models.dependency import TaskDependency
from mycelium_core.models.escalation import TaskEscalation
from mycelium_core.models.task import Task
from mycelium_core.operations import Kind, OpCtx, Operation, get, operation
from mycelium_core.services import decision_requests as svc
from mycelium_core.services import person_acts
from mycelium_core.services import waits as waits_svc
from mycelium_core.services.act_words import Reader, act_label, reader
from mycelium_core.services.shown_text import Said, clean, plain, separated
from mycelium_core.services.waits import Wait

DECISIONS = "decisions"

_PERSON_ONLY = (
    "an answer is the person's act, given in their own session: no MCP caller is known to "
    "be the person, so none answers"
)
_PROPOSE = "person:propose"

Status = Literal["open", "answered", "withdrawn", "expired"]


class DecisionIn(BaseModel):
    decision_id: uuid.UUID


class SaidOut(BaseModel):
    """A piece of a sentence. Draw each piece that is ``theirs`` apart from
    the words around it (an isolated element): somebody else wrote it, and
    its direction and its words are its own."""

    model_config = ConfigDict(from_attributes=True)

    text: str
    theirs: bool = Field(description="Written by somebody else: a title, a name, a reason.")


class ChoiceOut(BaseModel):
    value: str = Field(description="What to send.")
    label: str = Field(description="What it does, in the person's words.")


class ObjectOut(BaseModel):
    id: uuid.UUID
    label: str | None = Field(description="Its title or name; null if it is gone.")
    said: list[SaidOut] = Field(description="The same in pieces.")
    wait: Wait | None = Field(
        None, description="For a dependency: both tasks, why the one waits, and who said so."
    )


class FieldOut(BaseModel):
    name: str
    label: str
    value: str | None = Field(
        description="What it will be, in the person's words; null for a field naming objects."
    )
    said: list[SaidOut] = Field(description="The same in pieces; empty for objects.")
    raw: str | None = Field(
        description="The value as the act takes it, for an input to start from; null for "
        "objects and for a value the act removes."
    )
    choices: list[ChoiceOut] = Field(
        description="Every value it can take, when they are few; empty otherwise."
    )
    unset: bool = Field(description="The act removes this value; ``value`` says what is left.")
    objects: list[ObjectOut] = Field(description="The objects this field names.")
    editable: bool = Field(description="Whether the person may change it when answering.")


class ActOut(BaseModel):
    operation: str
    summary: str = Field(description="What the act does, in a few words of the person's language.")
    description: str = Field(description="What the act does, whole.")
    fields: list[FieldOut] = Field(description="Its arguments, in the person's words.")
    terms: dict[str, str] = Field(
        description="What it settles from things that may change meanwhile, a client's rate "
        "for one, by name. Send it back with the answer: it names the terms you read."
    )


class OptionOut(BaseModel):
    key: str = Field(description="The option's key, as the server assigned it.")
    kind: Literal["answer", "act"]
    label: str
    consequence: str = Field(description="What follows if the person picks it.")
    act: ActOut | None = Field(
        default=None, description="The act that runs, as the person's, when they pick it."
    )


class AnswerOut(BaseModel):
    via: Literal["option", "other", "move"]
    label: str | None = Field(
        description="The option picked, the person's own words, or the state moved into."
    )
    channel: str
    answered_at: dt.datetime
    result: Any = Field(None, description="What the act answered, when the answer ran one.")


class TaskRefOut(BaseModel):
    id: uuid.UUID
    title: str


class WorkerRefOut(BaseModel):
    id: uuid.UUID
    label: str | None = Field(
        description="The label the session gave its worker, which two sessions may share: "
        "show it as the session's words, with the id."
    )


class DecisionOut(BaseModel):
    id: uuid.UUID
    subject: Literal["escalation", "session", "act"]
    escalation_id: uuid.UUID | None
    session_id: uuid.UUID | None
    task: TaskRefOut | None = Field(
        description="For an escalation, the task that waits for the decision."
    )
    context: str
    question: str
    options: list[OptionOut]
    about: list[SaidOut] = Field(
        description="For a proposed act, what it would touch and settle, as its question says "
        "it, in pieces: its row in a list. Empty for any other request."
    )
    recommended: str = Field(description="The label of the recommended option.")
    recommendation: str = Field(description="Why it is recommended.")
    admits_other: bool = Field(description="Whether an answer in the person's words is admitted.")
    digest: str = Field(description="Send it back with the answer: it names the text you read.")
    status: Status
    answer: AnswerOut | None
    asked_by: str = Field(description="Who asked.")
    asker: list[SaidOut] = Field(description="The same in pieces.")
    worker: WorkerRefOut | None = Field(
        description="The working session that asked, which tells apart sessions sharing "
        "one agent token; null when no worker wrote the request."
    )
    created_at: dt.datetime
    revised_at: dt.datetime | None
    expires_at: dt.datetime | None = Field(description="Only a request about an act expires.")
    url: str = Field(description="Where the person reads and answers it.")


def _answer(row: DecisionRequest) -> AnswerOut | None:
    if row.answered_at is None or row.answered_via is None or row.channel is None:
        return None
    return AnswerOut(
        via=row.answered_via,
        label=svc.answer_label(row),
        channel=row.channel,
        answered_at=row.answered_at,
        result=row.result,
    )


async def _waits(
    ctx: OpCtx, op: Operation, params: dict[str, Any], language: str
) -> dict[str, tuple[str, Wait]]:
    """The dependencies the act names, by id, each with its sentence in the
    language the person chose: the same reader every other surface has."""
    ids = [
        uuid.UUID(str(params[t.field]))
        for t in op.targets
        if t.table == "task_dependencies" and params.get(t.field)
    ]
    if not ids:
        return {}
    found = await waits_svc.read(ctx.session, org_id=ctx.org_id, where=TaskDependency.id.in_(ids))
    # What somebody else wrote, on the page a person decides from.
    shown = [
        w.model_copy(
            update={
                "predecessor_title": clean(w.predecessor_title),
                "successor_title": clean(w.successor_title),
                "predecessor_state": clean(w.predecessor_state),
                "successor_state": clean(w.successor_state),
                "reason": clean(w.reason) if w.reason else w.reason,
            }
        )
        for w in found
    ]
    return {str(w.id): (waits_svc.sentence(w, language), w) for w in shown}


def _said(pieces: list[Said]) -> list[SaidOut]:
    return [SaidOut.model_validate(p) for p in pieces]


async def _act(ctx: OpCtx, option: dict[str, Any], who: Reader) -> ActOut:
    op = get(option["operation"])
    waits = await _waits(ctx, op, option["params"], who.lang)
    editable = set(option.get("editable") or ())
    return ActOut(
        operation=op.id,
        summary=act_label(op.id, option["params"], who.lang),
        description=op.doc,
        fields=[
            FieldOut(
                name=f.name,
                label=f.label,
                value=f.value,
                said=_said(f.said),
                raw=f.raw,
                choices=[ChoiceOut(value=v, label=words) for v, words in f.choices],
                objects=[
                    ObjectOut(
                        id=uuid.UUID(i),
                        label=waits[i][0] if i in waits else plain(label) or None,
                        said=_said(label),
                        wait=waits[i][1] if i in waits else None,
                    )
                    for i, label in f.objects
                ],
                editable=f.name in editable,
                unset=f.unset,
            )
            for f in await person_acts.describe(ctx.session, op.id, option["params"], who)
        ],
        terms={
            term.name: term.value
            for term in await person_acts.terms(ctx.session, op.id, option["params"], who)
        },
    )


async def _escalated_task(ctx: OpCtx, row: DecisionRequest) -> TaskRefOut | None:
    if row.escalation_id is None:
        return None
    found = (
        await ctx.session.execute(
            select(Task.id, Task.title)
            .join(TaskEscalation, TaskEscalation.task_id == Task.id)
            .where(TaskEscalation.id == row.escalation_id)
        )
    ).one_or_none()
    return TaskRefOut(id=found.id, title=clean(found.title)) if found is not None else None


async def _about(ctx: OpCtx, row: DecisionRequest, who: Reader) -> list[SaidOut]:
    if row.subject != DecisionSubject.act.value:
        return []
    act = next(o for o in row.options if o["kind"] == OptionKind.act.value)
    objects, details = await svc.act_about(
        ctx.session, act["operation"], act["params"], who, figures=True
    )
    return _said(separated(filter(None, (objects, details)), "; "))


async def _worker(ctx: OpCtx, row: DecisionRequest) -> WorkerRefOut | None:
    if row.worker_id is None:
        return None
    return WorkerRefOut(id=row.worker_id, label=await svc.worker_label(ctx.session, row))


async def decision_out(ctx: OpCtx, row: DecisionRequest) -> DecisionOut:
    """The whole request, as the person it asks reads it: the arguments of
    an act included, which are theirs (a budget's tokens and credits among
    them, docs/adr/0109)."""
    who = await reader(ctx.session, ctx.actor_id)
    asker = await svc.asked_by(ctx.session, row, who.lang)
    return DecisionOut(
        id=row.id,
        subject=row.subject,
        escalation_id=row.escalation_id,
        session_id=row.session_id,
        task=await _escalated_task(ctx, row),
        context=row.context,
        question=row.question,
        options=[
            OptionOut(
                key=o["key"],
                kind=o["kind"],
                label=o["label"],
                consequence=o["consequence"],
                act=await _act(ctx, o, who) if o["kind"] == OptionKind.act.value else None,
            )
            for o in row.options
        ],
        about=await _about(ctx, row, who),
        recommended=(svc.option(row, row.recommended_key) or {}).get("label", ""),
        recommendation=row.recommendation,
        admits_other=row.admits_other,
        digest=svc.text_digest(row),
        status=await svc.status(ctx.session, row),
        answer=_answer(row),
        asked_by=plain(asker),
        asker=_said(asker),
        worker=await _worker(ctx, row),
        created_at=row.created_at,
        revised_at=row.revised_at,
        expires_at=row.expires_at,
        url=svc.url(row.id, row.org_id),
    )


class PendingIn(BaseModel):
    limit: int = Field(50, ge=1, le=200)


class PendingOut(BaseModel):
    decisions: list[DecisionOut] = Field(description="Newest first.")


@operation(
    "decisions.pending",
    domain=DECISIONS,
    kind=Kind.READ,
    access=HUMAN_ONLY,
    params=PendingIn,
    result=PendingOut,
    only="rest",
    why=_PERSON_ONLY,
)
async def pending(ctx: OpCtx, p: PendingIn) -> PendingOut:
    """What waits for your decision: each question with its options and
    what follows from each, and each act proposed to you."""
    rows = await svc.open_for(ctx.session, org_id=ctx.org_id, person_id=ctx.actor_id, limit=p.limit)
    return PendingOut(decisions=[await decision_out(ctx, r) for r in rows])


@operation(
    "decisions.show",
    domain=DECISIONS,
    kind=Kind.READ,
    access=HUMAN_ONLY,
    params=DecisionIn,
    result=DecisionOut,
    only="rest",
    why=_PERSON_ONLY,
)
async def show(ctx: OpCtx, p: DecisionIn) -> DecisionOut:
    """One request that asks you: the context, the question, the options and
    their consequences, the recommendation, and its answer once given."""
    row = await svc.get(
        ctx.session, org_id=ctx.org_id, person_id=ctx.actor_id, request_id=p.decision_id
    )
    return await decision_out(ctx, row)


class AnswerIn(BaseModel):
    decision_id: uuid.UUID
    digest: str = Field(
        min_length=64, max_length=64, description="The digest of the text you read."
    )
    key: str | None = Field(default=None, max_length=16, description="The option's key.")
    label: str | None = Field(default=None, max_length=svc.LABEL_MAX, description="Its label.")
    other: str | None = Field(
        default=None,
        max_length=svc.TEXT_MAX,
        description="Your own words, where the request admits them.",
    )
    params: dict[str, Any] | None = Field(
        default=None, description="The editable arguments of the act you pick, as you set them."
    )
    terms: dict[str, Annotated[str, Field(max_length=80)]] | None = Field(
        default=None, max_length=20, description="The terms of the act you pick, as you read them."
    )


@operation(
    "decisions.answer",
    domain=DECISIONS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=AnswerIn,
    result=DecisionOut,
    only="rest",
    why=_PERSON_ONLY,
)
async def answer(ctx: OpCtx, p: AnswerIn) -> DecisionOut:
    """Answer a request that asks you: one option, by its key or label, or
    your own words where admitted. An option that runs an act runs it now,
    as yours. Refused if the text you read was revised (the current one
    comes back), if it was answered already (the answer that won comes
    back), if it expired, or if the act's terms are no longer the ones you
    read (what changed comes back)."""
    row = await svc.answer(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        request_id=p.decision_id,
        digest=p.digest,
        key=p.key,
        label=p.label,
        other=p.other,
        params=p.params,
        terms=p.terms,
    )
    return await decision_out(ctx, row)


class StatusOut(BaseModel):
    id: uuid.UUID
    status: Status
    question: str
    options: list[str] = Field(description="The labels offered.")
    answer: AnswerOut | None
    url: str = Field(description="Where the person reads and answers it.")
    expires_at: dt.datetime | None


@operation(
    "decisions.status",
    domain=DECISIONS,
    kind=Kind.READ,
    access=_PROPOSE,
    params=DecisionIn,
    result=StatusOut,
    only="mcp",
    why="the asker's view: the person reads the whole request with decisions.show",
)
async def status(ctx: OpCtx, p: DecisionIn) -> StatusOut:
    """Where a request asking your person stands: open, answered (with the
    answer, and what an act answered), withdrawn or expired. Requests are
    read only by credentials of the person they ask."""
    row = await svc.get(
        ctx.session, org_id=ctx.org_id, person_id=ctx.actor_id, request_id=p.decision_id
    )
    return StatusOut(
        id=row.id,
        status=await svc.status(ctx.session, row),
        question=row.question,
        options=[o["label"] for o in row.options],
        answer=_answer(row),
        url=svc.url(row.id, row.org_id),
        expires_at=row.expires_at,
    )


class ReviseIn(BaseModel):
    decision_id: uuid.UUID
    request: svc.RequestIn


@operation(
    "decisions.revise",
    domain=DECISIONS,
    kind=Kind.WRITE,
    access=_PROPOSE,
    params=ReviseIn,
    result=StatusOut,
    only="mcp",
    why="the asker revises its own question; the person answers it",
)
async def revise(ctx: OpCtx, p: ReviseIn) -> StatusOut:
    """Rewrite the text of a request you asked, still open: after the
    discussion changed what you would ask. Its digest changes with it, so
    an answer to the old text is refused."""
    row = await svc.revise(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        request_id=p.decision_id,
        request=p.request,
    )
    return StatusOut(
        id=row.id,
        status=await svc.status(ctx.session, row),
        question=row.question,
        options=[o["label"] for o in row.options],
        answer=_answer(row),
        url=svc.url(row.id, row.org_id),
        expires_at=row.expires_at,
    )
