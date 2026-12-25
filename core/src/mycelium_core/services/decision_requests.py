"""A question to a person, answered once (task 564847f4, docs/adr/0122).

Every thing a person decides goes through here: the question of an
escalation (``escalations``), an act an agent proposes for the person to run
(``op_tools``), and later a question asked from a session. The request is
written only when a person can decide it without asking back
(:func:`compose`): a context, a question, options each with its consequence,
labels a person tells apart, and a recommendation with its reason. A schema
cannot make prose clear; it does make sure nothing the person needs is
missing.

An answer names the request and the digest of the text it was shown
(:func:`answer`). A digest that is not the request's is refused with the
current text, so an answer never lands on a question the person did not
read; a second answer is refused with the one that won and its channel. An
answer picking an act runs it through the one executor of acts
(``person_acts.run``), in the same transaction. When the request is an
escalation's, the database closes the escalation in that same transaction
(``decision_requests_closes_escalation``, migration 0097): no path answers
the question and leaves the task waiting, or the reverse.

Only a person answers, in their own session: checked here for a readable
refusal and by the database for every session of the application. What
that does not cover is written in migration 0097.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core import operations as ops
from mycelium_core.config import get_settings
from mycelium_core.errors import ConflictError, DomainError, ForbiddenError, NotFoundError
from mycelium_core.i18n import MessageCode, render
from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.models.decision_request import (
    AnswerChannel,
    AnsweredVia,
    DecisionRequest,
    DecisionState,
    DecisionSubject,
    OptionKind,
)
from mycelium_core.models.escalation import TaskEscalation
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import audit, person_acts, person_decisions, person_notify
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import identities as identities_svc
from mycelium_core.services.act_words import Reader, act_label, reader
from mycelium_core.services.rbac import get_role
from mycelium_core.services.shown_text import (
    Said,
    clean,
    isolated,
    neutral,
    plain,
    quote,
    separated,
)
from mycelium_core.services.shown_text import (
    compose as compose_said,
)

ENTITY = "decision_request"

#: Longest context or question, as an escalation's proposal was.
TEXT_MAX = 8000
#: Longest label: a button, read at a glance.
LABEL_MAX = 120
#: Longest consequence.
CONSEQUENCE_MAX = 1000
#: Most options: past this the person is reading a menu, not deciding.
OPTIONS_MAX = 8

#: A label a person cannot tell apart from a position in a list: "1", "2.",
#: "(a)", "b)". The person answered "1" to escalations whose options were
#: numbered prose (docs/adr/0122, Context).
_NUMBERED = re.compile(r"^\(?([0-9]+|[a-z])[.)]?$", re.IGNORECASE)

Status = Literal["open", "answered", "withdrawn", "expired"]


class ActIn(BaseModel):
    """An act the option runs when the person picks it: an operation
    reserved to a person, its arguments, and the ones the person may change."""

    model_config = ConfigDict(extra="forbid")

    operation: str = Field(min_length=1, max_length=120, description="The operation's id.")
    params: dict[str, Any] = Field(description="Its arguments, as the operation takes them.")
    editable: list[str] = Field(
        default_factory=list,
        max_length=20,
        description="Arguments the person may change when answering; never one naming an "
        "object the act touches.",
    )


class OptionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(
        max_length=LABEL_MAX,
        description="What the option is, as a button reads: not a number or a letter.",
    )
    consequence: str = Field(
        max_length=CONSEQUENCE_MAX, description="What follows if the person picks it."
    )
    act: ActIn | None = Field(
        default=None,
        description="An act reserved to a person that runs, as theirs, when they pick it. "
        "Without one, picking the option records the answer and changes nothing: to end a "
        "dependency the act is tasks.release_dependency_hold with its dependency_id.",
    )


class RequestIn(BaseModel):
    """What the person reads. ``recommended`` is the label of the
    recommended option; ``recommendation`` says why."""

    model_config = ConfigDict(extra="forbid")

    context: str = Field(
        max_length=TEXT_MAX, description="What the person needs to know to decide, in prose."
    )
    question: str = Field(max_length=TEXT_MAX, description="The question, in one sentence.")
    options: list[OptionIn] = Field(
        max_length=OPTIONS_MAX, description="Each with its label and its consequence."
    )
    recommended: str = Field(
        max_length=LABEL_MAX, description="The label of the option you recommend."
    )
    recommendation: str = Field(max_length=TEXT_MAX, description="Why you recommend it.")
    admits_other: bool = Field(
        default=False, description="Whether the person may answer in their own words."
    )


@dataclass(frozen=True, slots=True)
class Composed:
    context: str
    question: str
    options: list[dict[str, Any]]
    recommended_key: str
    recommendation: str
    admits_other: bool
    digest: str


def _unreadable(code: MessageCode, **params: Any) -> DomainError:
    return DomainError(code, **params)


def _clean(text_: str | None) -> str:
    """As written, without the characters that act on the text around it: a
    question is read beside the button that answers it."""
    return neutral(text_ or "")


def _fold(label: str) -> str:
    return " ".join(label.split()).casefold()


def digest_of(
    *,
    context: str,
    question: str,
    options: Sequence[dict[str, Any]],
    recommended_key: str,
    recommendation: str,
    admits_other: bool,
) -> str:
    """sha256 of the text as shown: everything the person reads and every
    argument an act would run with, in one canonical spelling. The state of
    the objects an act touches is not text: it is checked when the act runs."""
    shown = {
        "context": context,
        "question": question,
        "options": [{k: v for k, v in o.items() if k != "targets"} for o in options],
        "recommended_key": recommended_key,
        "recommendation": recommendation,
        "admits_other": admits_other,
    }
    canonical = json.dumps(shown, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


async def compose(
    session: AsyncSession,
    req: RequestIn,
    *,
    org_id: uuid.UUID,
    person_id: uuid.UUID,
    escalation_id: uuid.UUID | None = None,
    check_state: bool = True,
) -> Composed:
    """The request as written, or the refusal naming what a person would
    miss. Each refusal has its own code. An act ``person_id`` could not run
    is refused with the act's own (``person_acts.write_down``).

    A question about a task (``escalation_id``) on which a person's decision
    that it is not to be done stands opens with that decision, in their words
    (:func:`_decided_already`), whoever writes the question and whatever it
    says of it: on 2026-12-22 a person was asked whether to give a sixth round
    to a task they had decided against twelve days before, and nothing in the
    question said so (task 76a015d2).

    ``check_state`` False writes an act down without the state of what it
    touches, for the acts the server itself offers on an escalation
    (``escalations``): their arguments are the task's own when the person
    answers, and the state check guards against an agent's proposal running
    on a world that moved since, which a server-written option is not."""
    context, question = _clean(req.context), _clean(req.question)
    if not context:
        raise _unreadable(MessageCode.DECISION_CONTEXT_MISSING)
    if not question:
        raise _unreadable(MessageCode.DECISION_QUESTION_MISSING)
    if len(context) > TEXT_MAX or len(question) > TEXT_MAX:
        raise _unreadable(MessageCode.DECISION_TEXT_TOO_LONG, limit=TEXT_MAX)
    if not req.options:
        raise _unreadable(MessageCode.DECISION_OPTIONS_MISSING)
    if len(req.options) > OPTIONS_MAX:
        raise _unreadable(MessageCode.DECISION_TOO_MANY_OPTIONS, limit=OPTIONS_MAX)
    # Before the asker's words and outside their limit: it is not theirs.
    decided = await _decided_already(
        session, org_id=org_id, person_id=person_id, escalation_id=escalation_id
    )
    if decided is not None:
        context = f"{decided}\n\n{context}"
    options: list[dict[str, Any]] = []
    seen: set[str] = set()
    keys: set[str] = set()
    for o in req.options:
        label, consequence = " ".join(neutral(o.label).split()), _clean(o.consequence)
        if not label or len(label) > LABEL_MAX:
            raise _unreadable(MessageCode.DECISION_LABEL_INVALID, label=label, limit=LABEL_MAX)
        if _NUMBERED.match(label):
            raise _unreadable(MessageCode.DECISION_LABEL_NUMBERED, label=label)
        if _fold(label) in seen:
            raise _unreadable(MessageCode.DECISION_LABEL_REPEATED, label=label)
        seen.add(_fold(label))
        if not consequence:
            raise _unreadable(MessageCode.DECISION_CONSEQUENCE_MISSING, label=label)
        if len(consequence) > CONSEQUENCE_MAX:
            raise _unreadable(MessageCode.DECISION_TEXT_TOO_LONG, limit=CONSEQUENCE_MAX)
        key = secrets.token_hex(4)
        while key in keys:  # pragma: no cover - 32 random bits, a handful of options
            key = secrets.token_hex(4)
        keys.add(key)
        option: dict[str, Any] = {
            "key": key,
            "kind": OptionKind.answer.value,
            "label": label,
            "consequence": consequence,
        }
        if o.act is not None:
            option["kind"] = OptionKind.act.value
            option.update(
                await person_acts.write_down(
                    session,
                    org_id=org_id,
                    person_id=person_id,
                    operation=o.act.operation,
                    params=o.act.params,
                    editable=o.act.editable,
                    check_state=check_state,
                )
            )
        options.append(option)
    recommendation = _clean(req.recommendation)
    recommended = next(
        (opt["key"] for opt in options if _fold(opt["label"]) == _fold(neutral(req.recommended))),
        None,
    )
    if recommended is None or not recommendation:
        raise _unreadable(MessageCode.DECISION_RECOMMENDATION_MISSING)
    if len(recommendation) > TEXT_MAX:
        raise _unreadable(MessageCode.DECISION_TEXT_TOO_LONG, limit=TEXT_MAX)
    return Composed(
        context=context,
        question=question,
        options=options,
        recommended_key=recommended,
        recommendation=recommendation,
        admits_other=req.admits_other,
        digest=digest_of(
            context=context,
            question=question,
            options=options,
            recommended_key=recommended,
            recommendation=recommendation,
            admits_other=req.admits_other,
        ),
    )


async def _decided_already(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    person_id: uuid.UUID,
    escalation_id: uuid.UUID | None,
) -> str | None:
    """The decision that stands on the task an escalation is of, as the
    person asked reads it, or None."""
    if escalation_id is None:
        return None
    task_id = (
        await session.execute(
            select(TaskEscalation.task_id).where(TaskEscalation.id == escalation_id)
        )
    ).scalar_one()
    d = (await person_decisions.standing(session, org_id=org_id, task_ids=[task_id])).get(task_id)
    if d is None:
        return None
    lang = await person_notify.language_of(session, person_id)
    mine = d.decided_by is not None and d.decided_by == await identities_svc.handle_for_user(
        session, user_id=person_id
    )
    return plain(
        compose_said(
            MessageCode.DECISION_CTX_YOU_DECIDED if mine else MessageCode.DECISION_CTX_DECIDED,
            lang,
            when=d.decided_at.date().isoformat(),
            who=d.decided_by or "?",
            reason=quote(d.reason, person_decisions.STANDING_REASON_CHARS),
        )
    )


async def create(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    person_id: uuid.UUID,
    subject: DecisionSubject,
    request: RequestIn,
    escalation_id: uuid.UUID | None = None,
    session_id: uuid.UUID | None = None,
    check_state: bool = True,
) -> DecisionRequest:
    """Write the request down for ``person_id``. Who asked and when, the
    database writes."""
    c = await compose(
        session,
        request,
        org_id=org_id,
        person_id=person_id,
        escalation_id=escalation_id,
        check_state=check_state,
    )
    row = DecisionRequest(
        org_id=org_id,
        person_id=person_id,
        subject=subject.value,
        escalation_id=escalation_id,
        session_id=session_id,
        context=c.context,
        question=c.question,
        options=c.options,
        recommended_key=c.recommended_key,
        recommendation=c.recommendation,
        admits_other=c.admits_other,
        digest=c.digest,
        state=DecisionState.open.value,
        created_by_kind="system",
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=ENTITY,
        entity_id=row.id,
        action="asked",
        diff={"subject": subject.value, "escalation_id": _s(escalation_id)},
    )
    return row


def _s(value: uuid.UUID | None) -> str | None:
    return str(value) if value is not None else None


async def _locked(
    session: AsyncSession, *, org_id: uuid.UUID, request_id: uuid.UUID
) -> DecisionRequest:
    row = (
        await session.execute(
            select(DecisionRequest)
            .where(DecisionRequest.id == request_id, DecisionRequest.org_id == org_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(MessageCode.DECISION_NOT_FOUND)
    return row


async def _expired(session: AsyncSession, row: DecisionRequest) -> bool:
    if row.expires_at is None:
        return False
    return bool(
        (await session.execute(text("SELECT :at <= now()"), {"at": row.expires_at})).scalar_one()
    )


async def status(session: AsyncSession, row: DecisionRequest) -> Status:
    """open, answered, withdrawn, or expired: open past its time, which
    nobody answers any more."""
    if row.state == DecisionState.open.value and await _expired(session, row):
        return "expired"
    return row.state  # type: ignore[return-value]  # a closed set, checked by the database


def option(row: DecisionRequest, key: str | None) -> dict[str, Any] | None:
    return next((o for o in row.options if o["key"] == key), None)


def answer_label(row: DecisionRequest) -> str | None:
    """The answer as the person gave it: the option's label, their own
    words, or the state they moved the task into. Never an index."""
    picked = option(row, row.answer_key)
    if picked is not None:
        return str(picked["label"])
    return row.answer_text


async def revise(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    request_id: uuid.UUID,
    request: RequestIn,
) -> DecisionRequest:
    """Rewrite an open request's text, and with it its digest: an answer to
    the text it replaced is refused. Only the credential that asked revises
    it, or the system for a request the system wrote."""
    row = await _locked(session, org_id=org_id, request_id=request_id)
    if actor_id is not None and row.person_id != actor_id:
        raise NotFoundError(MessageCode.DECISION_NOT_FOUND)
    caller = await caller_svc.current(session)
    if row.created_by_subject != caller.subject_id and not (
        row.created_by_kind == "system" and caller.cls == caller_svc.CallerClass.system
    ):
        raise ForbiddenError(MessageCode.DECISION_NOT_YOURS_TO_REVISE)
    if await status(session, row) != "open":
        raise ConflictError(MessageCode.DECISION_CLOSED, state=await status(session, row))
    c = await compose(
        session,
        request,
        org_id=org_id,
        person_id=row.person_id,
        escalation_id=row.escalation_id,
    )
    row.context, row.question, row.options = c.context, c.question, c.options
    row.recommended_key, row.recommendation = c.recommended_key, c.recommendation
    row.admits_other, row.digest = c.admits_other, c.digest
    await session.flush()
    await session.refresh(row)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=ENTITY,
        entity_id=row.id,
        action="revised",
        diff={"digest": c.digest},
    )
    return row


def texts(row: DecisionRequest) -> dict[str, Any]:
    """The texts of a request as whoever reads the task reads them, under
    the names an escalation's question has: what ``tasks.escalations`` and
    ``tasks.escalate`` answer, and what a cursor on one of them reads on
    (``read_text``), so the two cannot name a field differently."""
    return {
        "context": row.context,
        "question": row.question,
        "options": [{"label": o["label"], "consequence": o["consequence"]} for o in row.options],
        "recommendation": row.recommendation,
        "answer": answer_label(row),
    }


def text_digest(row: DecisionRequest) -> str:
    """The digest of the text the row holds, computed from it. The stored
    ``digest`` is not trusted: a session that rewrote the options and kept
    the digest would otherwise run an act the person never read (measured
    on the first port of the confirmation tests, 2026-12-15: an UPDATE of
    the options under the stored digest ran ``set_task_budget`` with the
    rewritten tokens)."""
    return digest_of(
        context=row.context,
        question=row.question,
        options=row.options,
        recommended_key=row.recommended_key,
        recommendation=row.recommendation,
        admits_other=row.admits_other,
    )


def shown(row: DecisionRequest) -> dict[str, Any]:
    """The text as the person reads it, with its digest: what a refusal for
    a stale digest returns, so the caller re-reads instead of guessing."""
    return {
        "id": str(row.id),
        "context": row.context,
        "question": row.question,
        "options": [
            {"key": o["key"], "label": o["label"], "consequence": o["consequence"]}
            for o in row.options
        ],
        "recommended": (option(row, row.recommended_key) or {}).get("label"),
        "recommendation": row.recommendation,
        "admits_other": row.admits_other,
        "digest": text_digest(row),
    }


async def _refuse_closed(session: AsyncSession, row: DecisionRequest) -> None:
    st = await status(session, row)
    if st == "answered":
        raise ConflictError(
            MessageCode.DECISION_ALREADY_ANSWERED,
            answer=answer_label(row),
            via=row.answered_via,
            channel=row.channel,
        )
    if st == "withdrawn":
        raise ConflictError(MessageCode.DECISION_CLOSED, state=st)
    if st == "expired":
        raise ConflictError(MessageCode.DECISION_EXPIRED)


#: The request whose answer is running its act, in this transaction: a move
#: that act makes answers every other question open on the task, not this one
#: (:func:`answer_by_move`).
_ANSWERING = "app.answering_decision"


async def answer(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    request_id: uuid.UUID,
    digest: str,
    key: str | None = None,
    label: str | None = None,
    other: str | None = None,
    params: dict[str, Any] | None = None,
    terms: dict[str, str] | None = None,
) -> DecisionRequest:
    """The person's answer: one option, by its key or its label, or their own
    words where the request admits them. Picking an act runs it, as theirs,
    with the editable arguments they gave and on the ``terms`` they read."""
    caller = await caller_svc.current(session)
    if not caller.is_person:
        raise ForbiddenError(MessageCode.DECISION_PERSON_ONLY)
    await get_role(session, org_id, actor_id)
    row = await _locked(session, org_id=org_id, request_id=request_id)
    if row.person_id != actor_id:
        # Someone else's question reads as absent (it is not theirs to see).
        raise NotFoundError(MessageCode.DECISION_NOT_FOUND)
    await _refuse_closed(session, row)
    if digest != text_digest(row):
        raise ConflictError(MessageCode.DECISION_DIGEST_MISMATCH, current=shown(row))
    given = sum(x is not None for x in (key, label, other))
    if given != 1:
        raise DomainError(MessageCode.DECISION_ANSWER_ONE)
    picked: dict[str, Any] | None = None
    if key is not None:
        picked = option(row, key)
    elif label is not None:
        picked = next((o for o in row.options if _fold(o["label"]) == _fold(label)), None)
    if (key is not None or label is not None) and picked is None:
        raise DomainError(
            MessageCode.DECISION_LABEL_UNKNOWN,
            labels=[o["label"] for o in row.options],
        )
    words = _clean(other) if other is not None else None
    if other is not None:
        if not row.admits_other:
            raise DomainError(MessageCode.DECISION_OTHER_NOT_ADMITTED)
        if not words or len(words) > TEXT_MAX:
            raise DomainError(MessageCode.DECISION_OTHER_INVALID, limit=TEXT_MAX)
    if params and (picked is None or picked["kind"] != OptionKind.act.value):
        raise DomainError(MessageCode.DECISION_PARAMS_NOT_ASKED)
    ran: dict[str, Any] | None = None
    result: Any = None
    if picked is not None and picked["kind"] == OptionKind.act.value:
        await session.execute(
            text("SELECT set_config(:k, :v, true)"), {"k": _ANSWERING, "v": str(row.id)}
        )
        ran, result = await person_acts.run(
            session, org_id=org_id, actor_id=actor_id, act=picked, edited=params, read=terms
        )
        await session.execute(text("SELECT set_config(:k, '', true)"), {"k": _ANSWERING})
    row.state = DecisionState.answered.value
    row.answered_via = (AnsweredVia.option if picked is not None else AnsweredVia.other).value
    row.answer_key = picked["key"] if picked is not None else None
    row.answer_text = words
    row.answer_params = {k: ran[k] for k in params} if ran is not None and params else None
    row.result = result
    row.channel = AnswerChannel.person_session.value
    row.answered_by_identity_id = await workers_svc.caller_identity(
        session, org_id=org_id, actor_id=actor_id, token_id=caller.token_id
    )
    await session.flush()
    await session.refresh(row)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=ENTITY,
        entity_id=row.id,
        action="answered",
        diff={
            "via": row.answered_via,
            "answer": answer_label(row),
            "operation": picked.get("operation") if picked is not None else None,
            "escalation_id": _s(row.escalation_id),
            "created_by_kind": row.created_by_kind,
            "created_by_identity_id": _s(row.created_by_identity_id),
        },
    )
    return row


async def answer_by_move(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    row: DecisionRequest,
    state_name: str,
) -> bool:
    """A person moving the task into a state that ends the work has answered
    its open question: the move is the answer. Not the request whose own act
    is making the move (:data:`_ANSWERING`), which its answer closes.
    Returns whether it answered."""
    answering = (
        await session.execute(text("SELECT current_setting(:k, true)"), {"k": _ANSWERING})
    ).scalar_one_or_none()
    if answering == str(row.id) or row.state != DecisionState.open.value:
        return False
    caller = await caller_svc.current(session)
    row.state = DecisionState.answered.value
    row.answered_via = AnsweredVia.move.value
    row.answer_text = state_name
    row.channel = AnswerChannel.person_session.value
    row.answered_by_identity_id = await workers_svc.caller_identity(
        session, org_id=org_id, actor_id=actor_id, token_id=caller.token_id
    )
    await session.flush()
    await session.refresh(row)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity=ENTITY,
        entity_id=row.id,
        action="answered",
        diff={"via": AnsweredVia.move.value, "answer": state_name},
    )
    return True


async def get(
    session: AsyncSession, *, org_id: uuid.UUID, person_id: uuid.UUID, request_id: uuid.UUID
) -> DecisionRequest:
    """A request asking ``person_id``, read by any of their credentials."""
    row = (
        await session.execute(
            select(DecisionRequest).where(
                DecisionRequest.id == request_id,
                DecisionRequest.org_id == org_id,
                DecisionRequest.person_id == person_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(MessageCode.DECISION_NOT_FOUND)
    return row


async def of_id(
    session: AsyncSession, *, org_id: uuid.UUID, request_id: uuid.UUID
) -> DecisionRequest | None:
    """A request of the workspace by id, whoever it asks: for a reader that
    checks on its own what the request is about (an escalation's task)."""
    return (
        await session.execute(
            select(DecisionRequest).where(
                DecisionRequest.id == request_id, DecisionRequest.org_id == org_id
            )
        )
    ).scalar_one_or_none()


async def of_escalation(session: AsyncSession, escalation_id: uuid.UUID) -> DecisionRequest:
    """An escalation's request: there is always one (migration 0097)."""
    return (
        await session.execute(
            select(DecisionRequest).where(DecisionRequest.escalation_id == escalation_id)
        )
    ).scalar_one()


async def of_escalations(
    session: AsyncSession, escalation_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, DecisionRequest]:
    if not escalation_ids:
        return {}
    rows = (
        await session.execute(
            select(DecisionRequest).where(DecisionRequest.escalation_id.in_(list(escalation_ids)))
        )
    ).scalars()
    return {r.escalation_id: r for r in rows if r.escalation_id is not None}


async def open_for(
    session: AsyncSession, *, org_id: uuid.UUID, person_id: uuid.UUID, limit: int = 50
) -> Sequence[DecisionRequest]:
    """What waits for ``person_id``, newest first; a request past its time
    is not listed, since nobody answers it."""
    return (
        (
            await session.execute(
                select(DecisionRequest)
                .where(
                    DecisionRequest.org_id == org_id,
                    DecisionRequest.person_id == person_id,
                    DecisionRequest.state == DecisionState.open.value,
                    (DecisionRequest.expires_at.is_(None))
                    | (DecisionRequest.expires_at > text("now()")),
                )
                .order_by(DecisionRequest.created_at.desc(), DecisionRequest.id.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )


def _option_line(row: DecisionRequest, o: dict[str, Any], lang: str) -> str:
    """One option as a message reads it. An escalation's option that carries
    no act says so: "remove the dependency", picked on 2026-12-19, recorded a
    decision and left the dependency there (task fe7fa7e7)."""
    line = f"- {isolated(o['label'])}: {isolated(o['consequence'])}"
    if row.subject != DecisionSubject.escalation.value or o["kind"] == OptionKind.act.value:
        return line
    return f"{line} {render(MessageCode.DECISION_OPT_RECORDS, lang)}"


def as_message(row: DecisionRequest, lang: str) -> list[str]:
    """The whole request as a message reads it, line by line: the context,
    the question, each option with its consequence, the recommendation and
    the link. Nothing is cut; a channel with a limit splits it."""
    recommended = (option(row, row.recommended_key) or {}).get("label", "")
    return [
        row.context,
        row.question,
        *(_option_line(row, o, lang) for o in row.options),
        render(
            MessageCode.DECISION_RECOMMENDED,
            lang,
            label=isolated(recommended),
            why=isolated(row.recommendation),
        ),
        url(row.id, row.org_id),
    ]


def url(request_id: uuid.UUID, org_id: uuid.UUID) -> str:
    """The page where the person reads and answers it, in its workspace."""
    base = get_settings().frontend_base_url.rstrip("/")
    return f"{base}/decisions/{request_id}?workspace={org_id}"


#: Most objects an act's question names; past them it says how many are left.
#: Ten titles read in a line of a list; ``tasks.decide`` takes up to 200.
ACT_OBJECTS_SHOWN = 10


async def act_about(
    session: AsyncSession,
    operation: str,
    params: dict[str, Any],
    who: Reader,
    *,
    figures: bool = False,
) -> tuple[list[Said], list[Said]]:
    """What an act would touch, and what else it settles, as its question and
    its row in the list say it: read by the server from the arguments it will
    run with, so two acts that do different things never read alike (three
    releases of different dependencies read word for word the same on
    2026-12-21, task 5f5e8241). Past :data:`ACT_OBJECTS_SHOWN` objects it
    says how many are left and a digest of which, since two long lists may
    share their first names. Either is empty where there is nothing to
    say. ``figures``: with the rates, for the row the person reads and never
    for the question, which is stored."""
    named = await person_acts.objects(session, operation, params, who)
    shown, rest = separated(named[:ACT_OBJECTS_SHOWN], ", "), named[ACT_OBJECTS_SHOWN:]
    if rest:
        shown = compose_said(
            MessageCode.DECISION_ACT_OBJECTS_MORE,
            who.lang,
            objects=shown,
            more=len(rest),
            digest=hashlib.sha256("\n".join(plain(r) for r in rest).encode()).hexdigest()[:8],
        )
    if len(named) > 1:
        shown = compose_said(
            MessageCode.DECISION_ACT_OBJECTS, who.lang, count=len(named), objects=shown
        )
    return shown, separated(
        await person_acts.details(session, operation, params, who, figures=figures), "; "
    )


async def _act_question(
    session: AsyncSession, op: ops.Operation, params: dict[str, Any], who: Reader
) -> str:
    """The question of a proposed act: the act first, in the server's words,
    then what it touches and settles, whose texts somebody else wrote."""
    label = act_label(op.id, params, who.lang)
    objects, details = await act_about(session, op.id, params, who)
    if objects:
        rest = [Said("; "), *details] if details else []
        said = compose_said(
            MessageCode.DECISION_ACT_QUESTION_ON,
            who.lang,
            summary=label,
            objects=objects,
            details=rest,
        )
    elif details:
        said = compose_said(
            MessageCode.DECISION_ACT_QUESTION_WITH, who.lang, summary=label, details=details
        )
    else:
        said = compose_said(MessageCode.DECISION_ACT_QUESTION, who.lang, summary=label)
    return plain(said)


async def asked_by(session: AsyncSession, row: DecisionRequest, lang: str) -> list[Said]:
    """Who asked, by identity and token."""
    return await person_acts.proposer(
        session,
        kind=row.created_by_kind,
        subject=row.created_by_subject,
        identity_id=row.created_by_identity_id,
        lang=lang,
    )


async def worker_label(session: AsyncSession, row: DecisionRequest) -> str | None:
    if row.worker_id is None:
        return None
    label = (
        await session.execute(select(AgentWorker.label).where(AgentWorker.id == row.worker_id))
    ).scalar_one_or_none()
    return clean(label or "") or None


async def act_message(session: AsyncSession, row: DecisionRequest, lang: str) -> list[str]:
    """What a message about a proposed act says before its own words: the
    act, and who asked for it, the working session included."""
    who = await asked_by(session, row, lang)
    if row.worker_id is None:
        asked = compose_said(MessageCode.DECISION_ACT_ASKED, lang, who=who)
    else:
        label, short = await worker_label(session, row), Said(f"({str(row.worker_id)[:8]})")
        named = [*quote(label), Said(" "), short] if label else [short]
        asked = compose_said(MessageCode.DECISION_ACT_ASKED_SESSION, lang, who=who, session=named)
    return [row.question, plain(asked)]


#: The kind of the message that tells a person an act waits for them.
NOTIFICATION_KIND_ACT = "person_confirmation"


async def propose_act(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    operation: str,
    params: BaseModel,
) -> DecisionRequest:
    """An act reserved to a person, asked for by a caller that is not known
    to be the person (any MCP caller, docs/adr/0066): written down as a
    request with two options, run it or not, for ``actor_id`` to answer in
    their own session. It expires (migration 0097), and the person is told
    on every channel that reaches them."""
    op = ops.get(operation)
    who = await reader(session, actor_id)
    lang = who.lang
    confirm = render(MessageCode.DECISION_OPT_CONFIRM, lang)
    args = params.model_dump(mode="json")
    row = await create(
        session,
        org_id=org_id,
        actor_id=actor_id,
        person_id=actor_id,
        subject=DecisionSubject.act,
        request=RequestIn(
            context=render(
                MessageCode.DECISION_ACT_CONTEXT,
                lang,
                # Its paragraphs, without the line breaks of the source file.
                description="\n\n".join(" ".join(p.split()) for p in op.doc.split("\n\n")),
            ),
            question=await _act_question(session, op, args, who),
            options=[
                OptionIn(
                    label=confirm,
                    consequence=render(MessageCode.DECISION_OPT_CONFIRM_THEN, lang),
                    act=ActIn(operation=op.id, params=args),
                ),
                OptionIn(
                    label=render(MessageCode.DECISION_OPT_DECLINE, lang),
                    consequence=render(MessageCode.DECISION_OPT_DECLINE_THEN, lang),
                ),
            ],
            recommended=confirm,
            recommendation=render(MessageCode.DECISION_REC_ACT, lang),
        ),
    )
    await person_notify.tell(
        session,
        org_id=org_id,
        person_id=actor_id,
        kind=NOTIFICATION_KIND_ACT,
        title=render(MessageCode.CONFIRM_TITLE, lang, summary=act_label(op.id, args, lang)),
        # The question names the objects. In the body and not the title,
        # which holds 300 characters: ten long titles do not fit there, and
        # the proposal was refused by the database (task 5f5e8241).
        body="\n".join(
            [
                *await act_message(session, row, lang),
                render(MessageCode.CONFIRM_BODY, lang, url=url(row.id, org_id)),
            ]
        ),
        dedupe_key=f"confirm:{row.id}",
    )
    return row
