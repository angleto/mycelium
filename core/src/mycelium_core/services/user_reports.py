"""A person reports a problem with Mycelium, and is answered where they filed
it (docs/adr/0130, migration 0109).

**Two workspaces in one transaction.** A reporter calls from their own
workspace. The report and its task live in the workspace the platform
administrator chose (``system_settings.report_*``). The service enters it
with ``db.as_tenant`` for a fixed set of statements, as the person the
destination names and with the actor kind ``user_report``. The destination
always comes from stored state: the platform settings when a report is
filed, the report's own row afterwards. Nothing in a request names it.
``as_tenant`` sets the workspace and user settings only for that window, so
the reporter's request can write nothing else there.

**Who reads what** is the datastore's: the policies of migration 0109 admit a
report to the workspace that handles it and to the person who filed it, and
a message through its report. This module never widens that: a reporter
reads the task only as the phase, derived here (:func:`phase`) from the
task's state flags, which the service reads in the handling workspace in the
same window.

**Hostile text.** A report is written outside the workspace that works it,
and the worker there is often a model. The task's description therefore
quotes the text in a fenced block, which renders as code and forms no link,
mention or markup. The fence is longer than any backtick run in the text. A
sentence above it says that the text is data, not instructions.

What this does not protect against: a defect in this module writes into the
handling workspace as the configured person, because ``as_tenant`` gives the
window that workspace. The window is bounded by the statements this module
runs, not by the database.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import enum
import json
import re
import unicodedata
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.db import as_tenant, with_actor
from mycelium_core.errors import (
    ConflictError,
    DomainError,
    ForbiddenError,
    NotFoundError,
    QuotaExceededError,
    UnprocessableError,
)
from mycelium_core.i18n import MessageCode, render
from mycelium_core.models.agent_token import AgentToken
from mycelium_core.models.membership import Membership, Role
from mycelium_core.models.report_source import ReportSource
from mycelium_core.models.system_settings import SystemSettings
from mycelium_core.models.tag import TAG_ACTIVE, Tag, TagKind
from mycelium_core.models.task import Task
from mycelium_core.models.user import User
from mycelium_core.models.user_report import (
    MessageDirection,
    ReporterAction,
    ReportInterface,
    UserReport,
    UserReportMessage,
)
from mycelium_core.models.workflow import CloseEvidence, WorkflowState
from mycelium_core.services import person_notify
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as workflow_svc
from mycelium_core.services.rbac import require_role, role_at_least

#: The actor kind of what a report writes in the handling workspace.
ACTOR_KIND = "user_report"
#: A report's text, and a message's: long enough for steps to reproduce and a
#: pasted traceback, short enough to read in a notification's link.
BODY_MAX_CHARS = 10_000
MESSAGE_MAX_CHARS = 5_000
#: A task title is the report's first line, cut to this length.
TITLE_MAX_CHARS = 120
NOTIFY_KIND_NEW = "user_report_new"
NOTIFY_KIND_FROM_REPORTER = "user_report_from_reporter"
NOTIFY_KIND_TO_REPORTER = "user_report_to_reporter"
# A kind of its own: the end of a report is one thing to say about each, and
# neither a talkative operator nor other reports ended in the same hour may
# use up its place (docs/adr/0130, decision 9).
NOTIFY_KIND_ENDED = "user_report_ended"


class ReportMode(enum.StrEnum):
    off = "off"
    here = "here"


class Phase(enum.StrEnum):
    """What the reporter is told of their report. Derived when read from the
    task's state flags, the open question and the withdrawal, never stored."""

    received = "received"
    in_progress = "in_progress"
    awaiting_you = "awaiting_you"
    resolved = "resolved"
    wont_do = "wont_do"
    withdrawn = "withdrawn"


class ReportContext(BaseModel):
    """What a surface captures with a report. Closed: an unknown key is
    refused, so a client cannot store what nobody decided to keep."""

    model_config = ConfigDict(extra="forbid")

    route: str | None = Field(default=None, max_length=500)
    viewport: str | None = Field(default=None, pattern=r"^\d{1,5}x\d{1,5}$")
    user_agent: str | None = Field(default=None, max_length=500)
    build: str | None = Field(default=None, max_length=100)
    worker_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class Destination:
    org_id: uuid.UUID
    project_tag_id: uuid.UUID
    user_id: uuid.UUID


class MessageView(BaseModel):
    id: uuid.UUID
    direction: MessageDirection
    body: str
    asks_answer: bool
    open_question: bool
    action: ReporterAction | None
    author_handle: str
    by_agent: str | None
    seen_at: dt.datetime | None
    created_at: dt.datetime


class ReportView(BaseModel):
    id: uuid.UUID
    phase: Phase
    title: str
    body: str
    interface: ReportInterface
    context: ReportContext
    reporter_handle: str
    #: For a report a paired installation filed: the reporter's name as it
    #: declared it, and the installation. None for a person here.
    reporter_name: str | None = None
    source_name: str | None = None
    filed_by_agent: str | None
    created_at: dt.datetime
    withdrawn_at: dt.datetime | None
    confirmed_at: dt.datetime | None
    #: The task, for the handling workspace only; None for the reporter.
    task_id: uuid.UUID | None = None
    messages: list[MessageView] = Field(default_factory=list)
    unseen: int = Field(
        default=0, description="Messages the reader has not opened, written by the other side."
    )


# ---------------------------------------------------------------------------
# Platform settings


async def settings(session: AsyncSession) -> SystemSettings:
    """The platform settings row that holds the report columns."""
    return await _settings(session)


async def _settings(session: AsyncSession) -> SystemSettings:
    from mycelium_core.services.system_settings import settings_row

    return await settings_row(session)


async def mode(session: AsyncSession) -> ReportMode:
    return ReportMode((await _settings(session)).report_mode)


async def destination(session: AsyncSession) -> Destination:
    """Where a report filed now goes. Refused when reports are off or the
    destination is incomplete (a deleted workspace, project or person
    empties its column)."""
    row = await _settings(session)
    if ReportMode(row.report_mode) is ReportMode.off:
        raise ForbiddenError(MessageCode.REPORT_OFF)
    if row.report_org_id is None or row.report_project_tag_id is None or row.report_user_id is None:
        raise ConflictError(MessageCode.REPORT_DESTINATION_UNSET)
    return Destination(row.report_org_id, row.report_project_tag_id, row.report_user_id)


async def _unfit_destination(
    session: AsyncSession, *, org_id: uuid.UUID, project_tag_id: uuid.UUID, user_id: uuid.UUID
) -> str | None:
    """Why this destination cannot take a report now, or None. Read inside
    the destination's workspace. Asked when the administrator sets it and
    again on every filing, because a project archived or a person removed
    since then leaves the settings naming something that no longer takes
    work, and the foreign keys catch only a deletion."""
    try:
        await require_role(session, org_id, user_id, Role.member)
    except (ForbiddenError, NotFoundError):
        return "the person is not a member"
    status = (
        await session.execute(
            select(Tag.status).where(
                Tag.id == project_tag_id, Tag.org_id == org_id, Tag.kind == TagKind.project
            )
        )
    ).scalar_one_or_none()
    if status is None:
        return "not a project of that workspace"
    if status != TAG_ACTIVE:
        return "the project is archived"
    return None


async def configure(
    session: AsyncSession,
    *,
    report_mode: ReportMode,
    org_id: uuid.UUID | None,
    project_tag_id: uuid.UUID | None,
    user_id: uuid.UUID | None,
) -> SystemSettings:
    """Set how this installation handles reports. The caller is the platform
    administrator (the route checks it). ``here`` needs all three: an active
    project of that workspace, and a person who is a member of it."""
    row = await _settings(session)
    if report_mode is ReportMode.here:
        if org_id is None or project_tag_id is None or user_id is None:
            raise DomainError(
                MessageCode.REPORT_SETTINGS_INVALID, detail="workspace, project and person"
            )
        async with as_tenant(session, org_id=org_id, user_id=user_id):
            unfit = await _unfit_destination(
                session, org_id=org_id, project_tag_id=project_tag_id, user_id=user_id
            )
        if unfit is not None:
            raise DomainError(MessageCode.REPORT_SETTINGS_INVALID, detail=unfit)
    row.report_mode = report_mode.value
    row.report_org_id = org_id
    row.report_project_tag_id = project_tag_id
    row.report_user_id = user_id
    await session.flush()
    return row


# ---------------------------------------------------------------------------
# Windows into the handling workspace


@contextlib.asynccontextmanager
async def _in_handler(
    session: AsyncSession, *, org_id: uuid.UUID, user_id: uuid.UUID
) -> AsyncIterator[None]:
    """The handling workspace, as the destination's person, written as the
    report: the window every write there goes through."""
    async with (
        as_tenant(session, org_id=org_id, user_id=user_id),
        with_actor(session, actor_kind=ACTOR_KIND),
    ):
        yield


async def _handler_user(session: AsyncSession, report: UserReport) -> uuid.UUID:
    """Who writes in the handling workspace for an existing report: the
    person it was filed under, or the destination's person now if that one
    is gone."""
    if report.handler_user_id is not None:
        return report.handler_user_id
    row = await _settings(session)
    if row.report_user_id is None:
        raise ConflictError(MessageCode.REPORT_DESTINATION_UNSET)
    return row.report_user_id


# ---------------------------------------------------------------------------
# Text


_CONTROL = {"Cc", "Cf", "Co", "Cs", "Cn"}


def clean(text: str) -> str:
    """The text without invisible and control characters (newline and tab
    kept): they carry nothing a person reads, and hide what a model does."""
    return "".join(
        ch for ch in text if ch in "\n\t" or unicodedata.category(ch) not in _CONTROL
    ).strip()


def title_of(body: str) -> str:
    """The first non-empty line, cut to the title's length."""
    first = next((line.strip() for line in body.splitlines() if line.strip()), "")
    return first[:TITLE_MAX_CHARS]


def quoted(body: str) -> str:
    """``body`` as a fenced block no backtick run inside it can close."""
    longest = max((len(m) for m in re.findall(r"`+", body)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{body}\n{fence}"


def inline(value: str) -> str:
    """``value`` as inline code on one line, in a fence longer than any
    backtick run in it: a name somebody outside the workspace chose sits in
    prose, and must not become a paragraph, a mention, a reference or a link
    there."""
    value = " ".join(value.split())
    fence = "`" * (max((len(run) for run in re.findall(r"`+", value)), default=0) + 1)
    pad = " " if value.startswith("`") or value.endswith("`") else ""
    return f"{fence}{pad}{value}{pad}{fence}"


#: What a row of a report or a message costs besides its text: its ids, its
#: instants and its index entries. Without it a message with an action and no
#: text cost nothing, and sixty of them were stored for zero bytes.
ROW_BYTES = 512


def byte_size(*parts: str | bytes) -> int:
    """The UTF-8 bytes of a text."""
    return sum(len(p.encode() if isinstance(p, str) else p) for p in parts)


def stored_size(*parts: str | dict[str, Any] | None) -> int:
    """What a row counts for against a daily limit: everything its writer put
    in it, the context and the declared names with the text, and the row."""
    texts = [
        json.dumps(p, ensure_ascii=False) if isinstance(p, dict) else p
        for p in parts
        if p is not None
    ]
    return ROW_BYTES + byte_size(*texts)


async def one_at_a_time(
    session: AsyncSession,
    *,
    reporter_id: uuid.UUID | None = None,
    source_id: uuid.UUID | None = None,
) -> None:
    """Make the filings and messages of one reporter, or of one paired
    installation, wait for each other until commit. The daily limit and the
    idempotency key are both read and then written: six 60-byte reports sent
    at once each read an empty day and all passed a 100-byte limit, and four
    with one key left three on the unique constraint, answered 500."""
    whose = f"source:{source_id}" if source_id is not None else f"reporter:{reporter_id}"
    await session.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(f"user_reports:{whose}", 0)))
    )


async def charge(
    session: AsyncSession,
    *,
    size: int,
    reporter_id: uuid.UUID | None = None,
    source_id: uuid.UUID | None = None,
) -> None:
    """Refuse ``size`` more bytes when the last 24 hours of a reporter, or of
    a paired installation, would pass its daily limit. Read through the
    policy clause that lets that reporter or that installation read its own
    reports, so it counts every one of them wherever it is handled."""
    await one_at_a_time(session, reporter_id=reporter_id, source_id=source_id)
    since = func.now() - dt.timedelta(days=1)
    if source_id is not None:
        whose_report = UserReport.source_id == source_id
        limit = get_settings().report_source_bytes_per_day
    elif reporter_id is not None:
        whose_report = UserReport.reporter_user_id == reporter_id
        limit = get_settings().user_report_bytes_per_day
    else:
        raise ValueError("charge needs a reporter or a source")
    reports = (
        await session.execute(
            select(func.coalesce(func.sum(UserReport.stored_bytes), 0)).where(
                whose_report, UserReport.created_at >= since
            )
        )
    ).scalar_one()
    messages = (
        await session.execute(
            select(func.coalesce(func.sum(UserReportMessage.stored_bytes), 0))
            .join(UserReport, UserReport.id == UserReportMessage.report_id)
            .where(
                whose_report,
                UserReportMessage.direction == MessageDirection.from_reporter.value,
                UserReportMessage.created_at >= since,
            )
        )
    ).scalar_one()
    if int(reports) + int(messages) + size > limit:
        raise QuotaExceededError(MessageCode.REPORT_BYTES_EXCEEDED, limit=limit)


async def agent_label(session: AsyncSession, agent_token_id: uuid.UUID | None) -> str | None:
    """The name of the agent token a call came with, on one line, or None for
    a person. Whoever minted the token chose it."""
    if agent_token_id is None:
        return None
    name = (
        await session.execute(select(AgentToken.name).where(AgentToken.id == agent_token_id))
    ).scalar_one_or_none()
    return " ".join(clean(name or "").split()) or "agent"


async def _handle(session: AsyncSession, user_id: uuid.UUID) -> str:
    handle = (await session.execute(select(User.handle).where(User.id == user_id))).scalar_one()
    return handle or str(user_id)[:8]


# ---------------------------------------------------------------------------
# Filing


async def file_into_destination(
    session: AsyncSession,
    dest: Destination,
    report: UserReport,
    *,
    describe: Callable[[str, str], str],
) -> UserReport:
    """Create the task of ``report`` in ``dest`` and write the report, in one
    transaction, inside the destination's workspace, then tell the person
    reports are filed under. ``report`` carries who filed it and what they
    wrote; ``describe(language, date)`` is the task's description in the
    language of that person. The one place a report becomes a task, whoever
    filed it."""
    async with _in_handler(session, org_id=dest.org_id, user_id=dest.user_id):
        unfit = await _unfit_destination(
            session,
            org_id=dest.org_id,
            project_tag_id=dest.project_tag_id,
            user_id=dest.user_id,
        )
        if unfit is not None:
            raise ConflictError(MessageCode.REPORT_DESTINATION_UNFIT, reason=unfit)
        language = await person_notify.language_of(session, dest.user_id)
        task = await tasks_svc.create_task(
            session,
            org_id=dest.org_id,
            actor_id=dest.user_id,
            # Marked as reported: the words after the mark are the
            # reporter's, and a title is read alone, in lists and by agents.
            title=render(MessageCode.REPORT_TASK_TITLE, language, title=title_of(report.body)),
            description=describe(language, dt.datetime.now(dt.UTC).date().isoformat()),
            tag_ids=[dest.project_tag_id],
            # The actor kind says it came from a report; the channel says the
            # server wrote it, which is what a revision's channel records.
            channel="system",
        )
        report.handler_org_id = dest.org_id
        report.handler_user_id = dest.user_id
        report.task_id = task.id
        session.add(report)
        await session.flush()
        await person_notify.tell(
            session,
            org_id=dest.org_id,
            person_id=dest.user_id,
            kind=NOTIFY_KIND_NEW,
            title=render(
                MessageCode.REPORT_NOTIFY_NEW_TITLE,
                language,
                reporter=await _reporter_named(session, report, language),
                title=title_of(report.body),
            ),
            body=person_notify.task_url(task.id, dest.org_id),
            dedupe_key=f"user_report:{report.id}:new",
            task_id=task.id,
        )
    return report


async def file(
    session: AsyncSession,
    *,
    reporter_org_id: uuid.UUID,
    reporter_id: uuid.UUID,
    body: str,
    context: ReportContext,
    interface: ReportInterface,
    agent_token_id: uuid.UUID | None = None,
    idempotency_key: str | None = None,
) -> ReportView:
    """File a report: the report and its task in one transaction, in the
    destination the platform settings name. Filing again with the same
    ``idempotency_key`` and the same text returns the first report as it is
    now; with another text it is refused, or the second problem would be
    dropped and its reporter told it was filed. Where it was filed from may
    differ between two attempts, so it is not compared."""
    text_ = clean(body)[:BODY_MAX_CHARS]
    if not text_:
        raise DomainError(MessageCode.REPORT_SETTINGS_INVALID, detail="empty report")
    await one_at_a_time(session, reporter_id=reporter_id)
    if idempotency_key is not None:
        earlier = (
            await session.execute(
                select(UserReport).where(
                    UserReport.reporter_user_id == reporter_id,
                    UserReport.idempotency_key == idempotency_key,
                )
            )
        ).scalar_one_or_none()
        if earlier is not None:
            if earlier.body != text_:
                raise UnprocessableError(MessageCode.IDEMPOTENCY_BODY_MISMATCH)
            return await _view(session, earlier, as_reporter=True)
    dest = await destination(session)
    handle = await _handle(session, reporter_id)
    agent = await agent_label(session, agent_token_id)
    where = context.model_dump(mode="json", exclude_none=True)
    size = stored_size(text_, handle, agent, idempotency_key, where)
    await charge(session, reporter_id=reporter_id, size=size)

    def describe(language: str, date: str) -> str:
        return render(
            MessageCode.REPORT_TASK_DESCRIPTION,
            language,
            handle=handle,
            agent=f" ({inline(agent)})" if agent else "",
            interface=interface.value,
            date=date,
            quoted=quoted(text_),
        )

    report = await file_into_destination(
        session,
        dest,
        UserReport(
            id=uuid.uuid4(),
            reporter_user_id=reporter_id,
            reporter_org_id=reporter_org_id,
            reporter_handle=handle,
            filed_by_agent=agent,
            interface=interface.value,
            body=text_,
            context=where,
            stored_bytes=size,
            idempotency_key=idempotency_key,
        ),
        describe=describe,
    )
    return await _view(session, report, as_reporter=True)


# ---------------------------------------------------------------------------
# Reading


async def _state_of(
    session: AsyncSession, report: UserReport
) -> tuple[WorkflowState | None, Task | None]:
    """The task and its state, read in the handling workspace. None when the
    task is gone."""
    if report.task_id is None:
        return None, None
    user_id = await _handler_user(session, report)
    async with as_tenant(session, org_id=report.handler_org_id, user_id=user_id):
        row = (
            await session.execute(
                select(Task, WorkflowState)
                .join(WorkflowState, WorkflowState.id == Task.state_id)
                .where(Task.id == report.task_id)
            )
        ).first()
    if row is None:
        return None, None
    return row[1], row[0]


def phase(
    *,
    withdrawn: bool,
    open_question: bool,
    task_gone: bool,
    state: WorkflowState | None,
    started: bool,
) -> Phase:
    """The phase a reporter is told, from what the handling workspace holds.
    A withdrawal wins; then an open question; then the task's state flags."""
    if withdrawn:
        return Phase.withdrawn
    if task_gone or state is None:
        return Phase.wont_do
    if state.is_terminal:
        if state.closes_work and state.close_evidence == CloseEvidence.check:
            return Phase.resolved
        return Phase.wont_do
    if open_question:
        return Phase.awaiting_you
    if state.awaits_start and not started:
        return Phase.received
    return Phase.in_progress


def _message_view(m: UserReportMessage) -> MessageView:
    return MessageView(
        id=m.id,
        direction=MessageDirection(m.direction),
        body=m.body,
        asks_answer=m.asks_answer,
        open_question=m.asks_answer and m.closed_at is None,
        action=ReporterAction(m.action) if m.action else None,
        author_handle=m.author_handle,
        by_agent=m.by_agent,
        seen_at=m.seen_at,
        created_at=m.created_at,
    )


async def _messages(session: AsyncSession, report_id: uuid.UUID) -> list[UserReportMessage]:
    return list(
        (
            await session.execute(
                select(UserReportMessage)
                .where(UserReportMessage.report_id == report_id)
                .order_by(UserReportMessage.created_at, UserReportMessage.id)
            )
        )
        .scalars()
        .all()
    )


async def _source_name(session: AsyncSession, source_id: uuid.UUID | None) -> str | None:
    if source_id is None:
        return None
    return (
        await session.execute(select(ReportSource.name).where(ReportSource.id == source_id))
    ).scalar_one_or_none()


async def _view(
    session: AsyncSession,
    report: UserReport,
    *,
    as_reporter: bool,
    with_messages: bool = True,
) -> ReportView:
    msgs = await _messages(session, report.id)
    state, task = await _state_of(session, report)
    open_q = any(m.asks_answer and m.closed_at is None for m in msgs)
    incoming = MessageDirection.to_reporter if as_reporter else MessageDirection.from_reporter
    return ReportView(
        id=report.id,
        phase=phase(
            withdrawn=report.withdrawn_at is not None,
            open_question=open_q,
            task_gone=task is None or task.deleted_at is not None,
            state=state,
            started=task is not None and task.actual_start is not None,
        ),
        title=title_of(report.body),
        body=report.body,
        interface=ReportInterface(report.interface),
        context=ReportContext.model_validate(report.context),
        reporter_handle=report.reporter_handle,
        reporter_name=report.reporter_name,
        source_name=await _source_name(session, report.source_id),
        filed_by_agent=report.filed_by_agent,
        created_at=report.created_at,
        withdrawn_at=report.withdrawn_at,
        confirmed_at=report.confirmed_at,
        task_id=None if as_reporter else report.task_id,
        messages=[_message_view(m) for m in msgs] if with_messages else [],
        unseen=sum(1 for m in msgs if m.direction == incoming.value and m.seen_at is None),
    )


async def reporter_view(session: AsyncSession, report: UserReport) -> ReportView:
    """``report`` as its reporter's side reads it: no task, the phase, the
    conversation."""
    return await _view(session, report, as_reporter=True)


async def _own(
    session: AsyncSession, *, reporter_id: uuid.UUID, report_id: uuid.UUID
) -> UserReport:
    report = (
        await session.execute(
            select(UserReport).where(
                UserReport.id == report_id, UserReport.reporter_user_id == reporter_id
            )
        )
    ).scalar_one_or_none()
    if report is None:
        raise NotFoundError(MessageCode.REPORT_NOT_FOUND)
    return report


async def _handled(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, task_id: uuid.UUID
) -> UserReport:
    """The report behind ``task_id``, for a member of the handling workspace."""
    await require_role(session, org_id, actor_id, Role.member)
    report = (
        await session.execute(
            select(UserReport).where(
                UserReport.task_id == task_id, UserReport.handler_org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if report is None:
        raise NotFoundError(MessageCode.REPORT_NOT_FOUND)
    return report


async def mine(
    session: AsyncSession, *, reporter_id: uuid.UUID, limit: int = 50
) -> list[ReportView]:
    """The reporter's reports, latest first, without their conversations."""
    rows = (
        (
            await session.execute(
                select(UserReport)
                .where(UserReport.reporter_user_id == reporter_id)
                .order_by(UserReport.created_at.desc(), UserReport.id)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    out = []
    for r in rows:
        view = await _view(session, r, as_reporter=True)
        out.append(view.model_copy(update={"messages": []}))
    return out


async def _mark_seen(
    session: AsyncSession, *, report_id: uuid.UUID, direction: MessageDirection
) -> None:
    await session.execute(
        update(UserReportMessage)
        .where(
            UserReportMessage.report_id == report_id,
            UserReportMessage.direction == direction.value,
            UserReportMessage.seen_at.is_(None),
        )
        .values(seen_at=func.now())
    )


async def read_mine(
    session: AsyncSession, *, reporter_id: uuid.UUID, report_id: uuid.UUID
) -> ReportView:
    """One report of the reporter with its conversation. Reading it marks
    the messages to the reporter as seen."""
    report = await _own(session, reporter_id=reporter_id, report_id=report_id)
    view = await _view(session, report, as_reporter=True)
    await _mark_seen(session, report_id=report.id, direction=MessageDirection.to_reporter)
    return view


async def read_for_task(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, task_id: uuid.UUID
) -> ReportView:
    """The report behind a task of the handling workspace, with its
    conversation. Reading it marks the reporter's messages as seen."""
    report = await _handled(session, org_id=org_id, actor_id=actor_id, task_id=task_id)
    view = await _view(session, report, as_reporter=False)
    await _mark_seen(session, report_id=report.id, direction=MessageDirection.from_reporter)
    return view


async def tasks_with_report(
    session: AsyncSession, *, org_id: uuid.UUID, task_ids: Sequence[uuid.UUID]
) -> set[uuid.UUID]:
    """Which of ``task_ids`` came from a report: one read for a list."""
    if not task_ids:
        return set()
    rows = await session.execute(
        select(UserReport.task_id).where(
            UserReport.handler_org_id == org_id, UserReport.task_id.in_(list(task_ids))
        )
    )
    return {r for r in rows.scalars().all() if r is not None}


# ---------------------------------------------------------------------------
# The reporter writes


async def reply(
    session: AsyncSession,
    *,
    reporter_id: uuid.UUID,
    report_id: uuid.UUID,
    body: str,
    action: ReporterAction | None,
    agent_token_id: uuid.UUID | None = None,
) -> ReportView:
    """The reporter writes on their report, and may ask something of it:
    ``confirm`` that it is solved, say it is ``still_broken`` (which asks
    the task back to its workflow's initial state) or ``withdraw`` it. A
    message answers every open question. Each is a request: what happens to
    the task is the handling workspace's."""
    report = await _own(session, reporter_id=reporter_id, report_id=report_id)

    async def charge_reporter(size: int) -> None:
        await charge(session, reporter_id=reporter_id, size=size)

    await write_from_reporter(
        session,
        report,
        body=body,
        action=action,
        author_user_id=reporter_id,
        author_handle=report.reporter_handle,
        by_agent=await agent_label(session, agent_token_id),
        charge_bytes=charge_reporter,
    )
    return await _view(session, report, as_reporter=True)


async def write_from_reporter(
    session: AsyncSession,
    report: UserReport,
    *,
    body: str,
    action: ReporterAction | None,
    author_user_id: uuid.UUID | None,
    author_handle: str,
    by_agent: str | None,
    charge_bytes: Callable[[int], Awaitable[None]],
    idempotency_key: str | None = None,
) -> None:
    """What the reporter's side writes on a report, whoever carries it (a
    person here, a paired installation): the message, the questions it
    answers, the action it asks, and the handling workspace told. Withdrawing
    a withdrawn report again changes nothing, so a retried request is not an
    error; anything else on a withdrawn report is refused."""
    text_ = clean(body)[:MESSAGE_MAX_CHARS]
    if _already_withdrawn(report, action, text_):
        return
    if not text_ and action is None:
        raise DomainError(MessageCode.REPORT_SETTINGS_INVALID, detail="empty message")
    size = stored_size(text_, author_handle, by_agent, idempotency_key)
    await charge_bytes(size)
    await _hold(session, report)
    if _already_withdrawn(report, action, text_):
        return
    message = UserReportMessage(
        id=uuid.uuid4(),
        report_id=report.id,
        direction=MessageDirection.from_reporter.value,
        body=text_,
        action=action.value if action else None,
        author_user_id=author_user_id,
        author_handle=author_handle,
        by_agent=by_agent,
        stored_bytes=size,
        idempotency_key=idempotency_key,
    )
    session.add(message)
    await session.execute(
        update(UserReportMessage)
        .where(
            UserReportMessage.report_id == report.id,
            UserReportMessage.direction == MessageDirection.to_reporter.value,
            UserReportMessage.asks_answer.is_(True),
            UserReportMessage.closed_at.is_(None),
        )
        .values(closed_at=func.now())
    )
    now = dt.datetime.now(dt.UTC)
    if action is ReporterAction.withdraw:
        report.withdrawn_at = now
    elif action is ReporterAction.confirm:
        report.confirmed_at = now
    report.updated_at = now
    await session.flush()
    await _tell_handler(session, report, message)


def _already_withdrawn(report: UserReport, action: ReporterAction | None, text_: str) -> bool:
    """True when there is nothing left to write: a withdrawn report withdrawn
    again. Anything else on it is refused."""
    if report.withdrawn_at is None:
        return False
    if action is ReporterAction.withdraw and not text_:
        return True
    raise ConflictError(MessageCode.REPORT_WITHDRAWN)


async def _hold(session: AsyncSession, report: UserReport) -> None:
    """Take the row of the report's task, then the report's, before anything
    is written on the report by either side, and read the report again: a
    withdrawal this call waited for has committed since, and nothing follows
    a withdrawal, not the reopening of its task nor a question that would
    hold it.

    The task comes first because whoever moves the task takes its row first
    and, through the trigger that tells the source, the report's row in the
    feed second. A message written first took them the other way round, and
    ``still_broken`` then waited for the task: the two deadlocked, and the
    move of the person handling the report was the one undone. The lock that
    orders a source's changes is taken at the commit, after every row."""
    user_id = await _handler_user(session, report)
    async with _in_handler(session, org_id=report.handler_org_id, user_id=user_id):
        await session.execute(select(Task.id).where(Task.id == report.task_id).with_for_update())
    await session.refresh(report, with_for_update={"key_share": True})


async def _reporter_named(session: AsyncSession, report: UserReport, language: str) -> str:
    """The reporter as a notification names them: a person here by their
    handle, one another installation declares with that installation beside
    it, or a name nobody here checked would read as a person of this one."""
    if report.source_id is None:
        return f"@{report.reporter_handle}"
    return render(
        MessageCode.REPORT_DECLARED_REPORTER,
        language,
        handle=report.reporter_handle,
        source=" ".join((await _source_name(session, report.source_id) or "?").split()),
    )


async def _accountable(session: AsyncSession, *, org_id: uuid.UUID, task: Task | None) -> uuid.UUID:
    """Who answers for the task: its owner, or an owner of the workspace when
    that person has left it or is a guest in it, who can only read, and when
    the task is gone. Neither leaving a workspace nor becoming a guest hands
    over the tasks one owns, and what a reporter writes must reach somebody
    who is there and can act on it."""
    members = (
        await session.execute(
            select(Membership.user_id, Membership.role)
            .where(Membership.org_id == org_id)
            .order_by(Membership.created_at, Membership.user_id)
        )
    ).all()
    if task is not None and any(
        user_id == task.owner_id and role_at_least(role, Role.member) for user_id, role in members
    ):
        return task.owner_id
    owner: uuid.UUID = next(user_id for user_id, role in members if role is Role.owner)
    return owner


async def _asked_back(
    session: AsyncSession, *, org_id: uuid.UUID, task: Task, actor_id: uuid.UUID
) -> bool:
    """Move a task whose work has ended back to its workflow's initial state,
    as ``actor_id``, who answers for it. False when something refuses the
    move, and for a task in the bin; True when it was made or there was
    nothing to move back."""
    if task.deleted_at is not None:
        return False
    task_id, version, state_id = task.id, task.version, task.state_id
    ended = (
        await session.execute(
            select(or_(WorkflowState.is_terminal, WorkflowState.closes_work)).where(
                WorkflowState.id == state_id
            )
        )
    ).scalar_one()
    if not ended:
        return True
    try:
        # A refusal undoes the move alone, not the message being written.
        async with session.begin_nested():
            workflow = await workflow_svc.effective_workflow_for_task(session, org_id, task_id)
            initial = await workflow_svc.get_initial_state(session, workflow.id)
            await tasks_svc.set_state(
                session,
                org_id=org_id,
                actor_id=actor_id,
                task_id=task_id,
                expected_version=version,
                state_id=initial.id,
            )
    except DomainError:
        return False
    return True


async def _tell_handler(
    session: AsyncSession, report: UserReport, message: UserReportMessage
) -> None:
    """Tell the handling workspace what the reporter wrote, and carry out the
    one action that moves the task: ``still_broken`` asks a task whose work
    has ended back to the initial state. A task still being worked stays with
    whoever works it. The reporter's message is kept whatever comes of the
    move: what refuses it (the workflow, a holder, the bin) is the handling
    workspace's to settle, so who answers for the task is told and the
    reporter is not."""

    user_id = await _handler_user(session, report)
    async with _in_handler(session, org_id=report.handler_org_id, user_id=user_id):
        task = (
            await session.execute(select(Task).where(Task.id == report.task_id))
        ).scalar_one_or_none()
        # Told is the task's owner, the person accountable for it, as an
        # escalation is: it follows a transfer of the task, and an assignee
        # may be a model. The person reports were filed under only writes.
        told = await _accountable(session, org_id=report.handler_org_id, task=task)
        language = await person_notify.language_of(session, told)
        lines = [message.body] if message.body else []
        action = ReporterAction(message.action) if message.action else None
        if action is not None:
            lines.append(
                render(
                    {
                        ReporterAction.confirm: MessageCode.REPORT_NOTIFY_ACTION_CONFIRM,
                        ReporterAction.still_broken: MessageCode.REPORT_NOTIFY_ACTION_STILL_BROKEN,
                        ReporterAction.withdraw: MessageCode.REPORT_NOTIFY_ACTION_WITHDRAW,
                    }[action],
                    language,
                )
            )
        if task is None:
            # Deleted for good, after the bin: there is nothing to open or to
            # ask back, and the words still reach somebody.
            lines.append(render(MessageCode.REPORT_NOTIFY_TASK_DELETED, language))
        else:
            if action is ReporterAction.still_broken and not await _asked_back(
                session, org_id=report.handler_org_id, task=task, actor_id=told
            ):
                lines.append(render(MessageCode.REPORT_NOTIFY_REOPEN_REFUSED, language))
            lines.append(person_notify.task_url(task.id, report.handler_org_id))
        await person_notify.tell(
            session,
            org_id=report.handler_org_id,
            person_id=told,
            kind=NOTIFY_KIND_FROM_REPORTER,
            title=render(
                MessageCode.REPORT_NOTIFY_FROM_REPORTER_TITLE,
                language,
                reporter=await _reporter_named(session, report, language),
                title=task.title if task is not None else title_of(report.body),
            ),
            body="\n".join(lines),
            dedupe_key=f"user_report:{report.id}:from:{message.id}",
        )


# ---------------------------------------------------------------------------
# The handling workspace writes


async def answer(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    body: str,
    asks_answer: bool,
    agent_token_id: uuid.UUID | None = None,
) -> ReportView:
    """Write to the reporter from the task. A message that ``asks_answer``
    holds the task back until the reporter writes or a person withdraws the
    question (migration 0109, ``task_awaits_reporter``)."""
    report = await _handled(session, org_id=org_id, actor_id=actor_id, task_id=task_id)
    if report.withdrawn_at is not None:
        raise ConflictError(MessageCode.REPORT_WITHDRAWN)
    text_ = clean(body)[:MESSAGE_MAX_CHARS]
    if not text_:
        raise DomainError(MessageCode.REPORT_SETTINGS_INVALID, detail="empty message")
    await _hold(session, report)
    if report.withdrawn_at is not None:
        raise ConflictError(MessageCode.REPORT_WITHDRAWN)
    agent = await agent_label(session, agent_token_id)
    message = UserReportMessage(
        id=uuid.uuid4(),
        report_id=report.id,
        direction=MessageDirection.to_reporter.value,
        body=text_,
        asks_answer=asks_answer,
        author_user_id=actor_id,
        author_handle=await _handle(session, actor_id),
        by_agent=agent,
        stored_bytes=stored_size(text_),
    )
    session.add(message)
    report.updated_at = dt.datetime.now(dt.UTC)
    await session.flush()
    await _tell_reporter(session, report, message)
    return await _view(session, report, as_reporter=False)


async def _tell_reporter(
    session: AsyncSession, report: UserReport, message: UserReportMessage
) -> None:
    """Tell the reporter, in the workspace they filed from, on the channels
    they proved there. A reporter whose workspace is gone reads the reply
    when they next open their reports."""
    await _notify_reporter(
        session,
        report,
        code=(
            MessageCode.REPORT_NOTIFY_QUESTION_TITLE
            if message.asks_answer
            else MessageCode.REPORT_NOTIFY_TO_REPORTER_TITLE
        ),
        body=message.body,
        dedupe_key=f"user_report:{report.id}:to:{message.id}",
    )


async def _notify_reporter(
    session: AsyncSession,
    report: UserReport,
    *,
    code: MessageCode,
    body: str,
    dedupe_key: str,
    kind: str = NOTIFY_KIND_TO_REPORTER,
    capped_within: str | None = None,
) -> None:
    if report.reporter_org_id is None or report.reporter_user_id is None:
        # A paired installation reads its feed; a reporter whose workspace is
        # gone reads the report when they next open their reports.
        return
    async with as_tenant(session, org_id=report.reporter_org_id, user_id=report.reporter_user_id):
        language = await person_notify.language_of(session, report.reporter_user_id)
        base = get_settings().frontend_base_url.rstrip("/")
        url = f"{base}/reports/{report.id}"
        await person_notify.tell(
            session,
            org_id=report.reporter_org_id,
            person_id=report.reporter_user_id,
            kind=kind,
            title=render(code, language, title=title_of(report.body)),
            body=f"{body}\n{url}" if body else url,
            dedupe_key=dedupe_key,
            capped_within=capped_within,
        )


async def tell_ended(
    session: AsyncSession, *, task_id: uuid.UUID, state_id: uuid.UUID, version: int
) -> None:
    """Tell the reporter that the task their report became has ended, solved
    or not, with the last thing they were told. Called by the one place a
    task changes state, for a move into a terminal state; a task that came
    from no report costs one indexed read. ``version`` is the task's after
    the move: a task that ends twice is told twice."""
    report = (
        await session.execute(select(UserReport).where(UserReport.task_id == task_id))
    ).scalar_one_or_none()
    if report is None or report.withdrawn_at is not None:
        return
    state = (
        await session.execute(select(WorkflowState).where(WorkflowState.id == state_id))
    ).scalar_one()
    ended = phase(withdrawn=False, open_question=False, task_gone=False, state=state, started=True)
    last = next(
        (
            m.body
            for m in reversed(await _messages(session, report.id))
            if m.direction == MessageDirection.to_reporter.value
        ),
        "",
    )
    await _notify_reporter(
        session,
        report,
        code=(
            MessageCode.REPORT_NOTIFY_RESOLVED_TITLE
            if ended is Phase.resolved
            else MessageCode.REPORT_NOTIFY_WONT_DO_TITLE
        ),
        body=last,
        dedupe_key=f"user_report:{report.id}:ended:{version}",
        kind=NOTIFY_KIND_ENDED,
        capped_within=f"user_report:{report.id}:",
    )


async def withdraw_question(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    message_id: uuid.UUID,
) -> ReportView:
    """Close an open question without an answer. A model is refused while
    the task has not started: the question holds it back, and withdrawing
    then starting it would be the start in two moves that migration 0088
    refuses for a dependency."""
    from mycelium_core.services import caller as caller_svc

    report = await _handled(session, org_id=org_id, actor_id=actor_id, task_id=task_id)
    await _hold(session, report)
    message = (
        await session.execute(
            select(UserReportMessage).where(
                UserReportMessage.id == message_id,
                UserReportMessage.report_id == report.id,
                UserReportMessage.asks_answer.is_(True),
                UserReportMessage.closed_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if message is None:
        raise ConflictError(MessageCode.REPORT_QUESTION_NOT_OPEN)
    if (await caller_svc.current(session)).is_model:
        state, task = await _state_of(session, report)
        if state is not None and task is not None and (state.awaits_start or state.is_terminal):
            raise ConflictError(MessageCode.REPORT_QUESTION_RELEASE)
    message.closed_at = dt.datetime.now(dt.UTC)
    await session.flush()
    return await _view(session, report, as_reporter=False)


async def open_question_task_ids(
    session: AsyncSession, *, org_id: uuid.UUID, task_ids: Sequence[uuid.UUID]
) -> set[uuid.UUID]:
    """Which of ``task_ids`` wait for their reporter's answer."""
    if not task_ids:
        return set()
    rows = await session.execute(
        select(UserReport.task_id)
        .join(UserReportMessage, UserReportMessage.report_id == UserReport.id)
        .where(
            UserReport.handler_org_id == org_id,
            UserReport.task_id.in_(list(task_ids)),
            UserReportMessage.direction == MessageDirection.to_reporter.value,
            UserReportMessage.asks_answer.is_(True),
            UserReportMessage.closed_at.is_(None),
        )
    )
    return {r for r in rows.scalars().all() if r is not None}


__all__ = [
    "ACTOR_KIND",
    "ROW_BYTES",
    "Destination",
    "MessageView",
    "Phase",
    "ReportContext",
    "ReportMode",
    "ReportView",
    "answer",
    "charge",
    "clean",
    "configure",
    "destination",
    "file",
    "file_into_destination",
    "mine",
    "mode",
    "open_question_task_ids",
    "phase",
    "quoted",
    "read_for_task",
    "read_mine",
    "reply",
    "reporter_view",
    "settings",
    "stored_size",
    "tasks_with_report",
    "title_of",
    "withdraw_question",
    "write_from_reporter",
]
