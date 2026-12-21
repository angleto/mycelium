"""Time tracking service (docs/adr/0002, FR-5).

A live timer is a ``time_entries`` row with ``ended_at IS NULL``. The
single-running-timer invariant is enforced by a partial unique index
(migration 0006), not only here. The billing rate is snapshotted from
the task's project profile at creation, so later rate edits never
rewrite history. The first activity on a task sets ``task.actual_start``
(set-once, earliest-wins), feeding the deterministic scheduler residual
(FR-4): it is system-derived, written outside optimistic concurrency
like the derived schedule, so it never raises spurious 409s on user
edits.

Who a timer belongs to is the server's decision (docs/adr/0083). A person,
the one serial caller, keeps one running serial timer, and starting another
stops it. Every other caller is a model or the server, never serial with
the person: it times as the worker it works as, one running timer per
worker, beside the person's and beside other agents'. It cannot touch an
entry of the person's. It pauses and resumes its own timer, but an agent's
entry never holds a pause: pausing ends it and resuming starts the next one
(see :func:`pause_timer`). Corrections and deletions are the person's. A
model may add a finished entry to the person's time
(docs/adr/0089), which records who wrote it; the surfaces let only an
assistant granted ``time:log`` reach that call.
"""

from __future__ import annotations

import datetime as dt
import enum
import itertools
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Any

from sqlalchemy import Integer, Select, cast, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.concurrency import optimistic_update
from mycelium_core.errors import DomainError, ForbiddenError, NotFoundError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_session import AgentSession
from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.models.client_profile import ClientProfile
from mycelium_core.models.identity import Identity
from mycelium_core.models.membership import Role
from mycelium_core.models.note import Note
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.task import ExecKind, Task
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.models.time_entry import TimeEntry, TimeSource
from mycelium_core.models.user import User
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import audit, economics
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import note_links as note_links_svc
from mycelium_core.services.rbac import require_role
from mycelium_core.services.tasks import get_task
from mycelium_core.services.users import normalize_timezone
from mycelium_core.timewindow import resolve_tz

_UPDATABLE = frozenset({"memo", "billable", "task_id", "started_at", "ended_at", "note_id"})


async def _task_id_for_note(
    session: AsyncSession, *, org_id: uuid.UUID, note_id: uuid.UUID
) -> uuid.UUID:
    """Proposal A: a note is the work log of exactly one task. Load the
    note RLS-scoped in-org (NOTE_NOT_FOUND if absent / cross-org). The
    note MUST already be linked to a task, else NOTE_NOT_LINKED_TO_TASK
    (you cannot bill time to a note that has no task to roll up to).

    docs/adr/0029 P3: the link comes through the typed
    ``note_task_link`` (resolved via ``primary_task_id_for_note``)
    instead of the legacy ``Note.task_id`` column.
    """
    note = (
        await session.execute(select(Note).where(Note.id == note_id, Note.deleted_at.is_(None)))
    ).scalar_one_or_none()
    if note is None:
        raise NotFoundError(MessageCode.NOTE_NOT_FOUND)
    task_id = await note_links_svc.primary_task_id_for_note(session, org_id=org_id, note_id=note_id)
    if task_id is None:
        raise DomainError(MessageCode.NOTE_NOT_LINKED_TO_TASK)
    return task_id


async def _resolve_billing_task(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID | None,
    note_id: uuid.UUID | None,
) -> uuid.UUID:
    """The billing task for a new/edited entry. With a ``note_id`` the
    task is derived from ``note.task_id`` (Proposal A); if ``task_id``
    is also given the two MUST agree (DOMAIN_ERROR otherwise). Without a
    note the explicit ``task_id`` is used as-is. The caller still
    validates task existence (``get_task``) for the no-note path."""
    if note_id is not None:
        note_task = await _task_id_for_note(session, org_id=org_id, note_id=note_id)
        if task_id is not None and task_id != note_task:
            raise DomainError(MessageCode.DOMAIN_ERROR)
        return note_task
    if task_id is None:
        # No note to derive a billing task from and no explicit task:
        # there is nothing to roll the time up to.
        raise DomainError(MessageCode.TIME_ENTRY_INVALID)
    return task_id


class ReportGroup(enum.StrEnum):
    project = "project"
    client = "client"
    generic = "generic"
    user = "user"
    task = "task"
    task_memo = "task_memo"


@dataclass(frozen=True)
class ReportRow:
    key: str | None
    label: str | None
    seconds: int
    billable_seconds: int
    amount: Decimal
    currency: str


def _now() -> dt.datetime:
    return dt.datetime.now(tz=dt.UTC)


async def _rate(
    session: AsyncSession, task_id: uuid.UUID, *, agent: bool = False
) -> tuple[Decimal | None, str, bool]:
    """Rate + currency (from the task's project) + the billable default
    (from that project's CLIENT — billing is a client relationship).
    Defaults (no project / no client): no rate, EUR, billable. An agent's
    entry takes the client's agent rate, or its hourly rate when there is
    none (docs/adr/0083)."""
    project = (await _structural_keys(session, [task_id], TagKind.project)).get(task_id)
    if project is None:
        return (None, "EUR", True)
    project_tag_id = project[0]
    prof = (
        await session.execute(select(ProjectProfile).where(ProjectProfile.tag_id == project_tag_id))
    ).scalar_one_or_none()
    if prof is None or prof.client_tag_id is None:
        return (None, "EUR", True)
    # Rate, currency AND billable default all live on the client.
    cp = (
        await session.execute(
            select(ClientProfile).where(ClientProfile.tag_id == prof.client_tag_id)
        )
    ).scalar_one_or_none()
    if cp is None:
        return (None, "EUR", True)
    rate = cp.agent_hourly_rate if agent and cp.agent_hourly_rate is not None else cp.hourly_rate
    return (rate, cp.currency, cp.default_billable)


def _effective_billable(explicit: bool | None, task: Task, client_default: bool) -> bool:
    """Explicit arg wins; else the task override; else the client's
    default_billable (true with no client)."""
    if explicit is not None:
        return explicit
    if task.billable is not None:
        return task.billable
    return client_default


async def _touch_actual_start(session: AsyncSession, task_id: uuid.UUID, ts: dt.datetime) -> None:
    """Earliest-wins, set-once derived marker (no version bump)."""
    await session.execute(
        update(Task)
        .where(
            Task.id == task_id,
            (Task.actual_start.is_(None)) | (Task.actual_start > ts),
        )
        .values(actual_start=ts)
    )


async def get_entry(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, entry_id: uuid.UUID
) -> TimeEntry:
    """One entry, if the caller may read it (``services.economics``): an
    owner reads anyone's, anyone else their own. Another person's entry is
    answered as a missing one, so a guess at an id does not learn that it
    exists."""
    e = await _load_entry(session, org_id=org_id, entry_id=entry_id)
    if e.user_id != actor_id and not await economics.reads_all(
        session, org_id=org_id, actor_id=actor_id
    ):
        raise NotFoundError(MessageCode.TIME_ENTRY_NOT_FOUND)
    return e


async def _load_entry(
    session: AsyncSession, *, org_id: uuid.UUID, entry_id: uuid.UUID
) -> TimeEntry:
    """The entry with no check of who reads it, for the timer operations
    that have just written it; a surface reads through :func:`get_entry`."""
    e = (
        await session.execute(select(TimeEntry).where(TimeEntry.id == entry_id))
    ).scalar_one_or_none()
    if e is None:
        raise NotFoundError(MessageCode.TIME_ENTRY_NOT_FOUND)
    return e


async def running_entries(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, user_id: uuid.UUID
) -> list[TimeEntry]:
    """The user's own live timers (serial + any parallel ones). An agent's
    are its worker's, not the person's to pause or stop by task, and are
    left out: every surface that reads this offers those controls.

    Another person's timers are an owner's to read (``services.economics``)."""
    # A check only: with a person named, the filter returns that person or
    # refuses, so there is nothing to narrow.
    await economics.time_owner_filter(session, org_id=org_id, actor_id=actor_id, user_id=user_id)
    return list(
        (
            await session.execute(
                select(TimeEntry)
                .where(
                    TimeEntry.user_id == user_id,
                    TimeEntry.worker_id.is_(None),
                    TimeEntry.ended_at.is_(None),
                )
                .order_by(TimeEntry.started_at)
            )
        )
        .scalars()
        .all()
    )


async def running_serial(
    session: AsyncSession, *, org_id: uuid.UUID, user_id: uuid.UUID
) -> TimeEntry | None:
    """The single mutually-exclusive timer (parallel = false), if any."""
    return (
        await session.execute(
            select(TimeEntry).where(
                TimeEntry.user_id == user_id,
                TimeEntry.ended_at.is_(None),
                TimeEntry.parallel.is_(False),
            )
        )
    ).scalar_one_or_none()


async def running_for_task(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    task_id: uuid.UUID,
) -> TimeEntry | None:
    return (
        await session.execute(
            select(TimeEntry).where(
                TimeEntry.user_id == user_id,
                TimeEntry.task_id == task_id,
                TimeEntry.worker_id.is_(None),
                TimeEntry.ended_at.is_(None),
            )
        )
    ).scalar_one_or_none()


async def _running_for_worker(
    session: AsyncSession, *, worker_id: uuid.UUID, task_id: uuid.UUID | None = None
) -> TimeEntry | None:
    """The worker's running timer, at most one (migration 0043)."""
    stmt = select(TimeEntry).where(TimeEntry.worker_id == worker_id, TimeEntry.ended_at.is_(None))
    if task_id is not None:
        stmt = stmt.where(TimeEntry.task_id == task_id)
    return (await session.execute(stmt)).scalar_one_or_none()


async def _last_ended_for_worker(
    session: AsyncSession, *, worker_id: uuid.UUID, task_id: uuid.UUID | None = None
) -> TimeEntry | None:
    """The worker's most recently ended timer entry: what an agent's pause
    ended, and what its resume starts again. Manual entries carry no worker,
    so every entry read here is a timer's."""
    stmt = select(TimeEntry).where(
        TimeEntry.worker_id == worker_id, TimeEntry.ended_at.is_not(None)
    )
    if task_id is not None:
        stmt = stmt.where(TimeEntry.task_id == task_id)
    stmt = stmt.order_by(TimeEntry.ended_at.desc(), TimeEntry.started_at.desc()).limit(1)
    return (await session.execute(stmt)).scalar_one_or_none()


async def _timer_worker(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    worker_id: uuid.UUID | None,
) -> uuid.UUID | None:
    """The worker a timer call acts as: None for a person, whose timer is
    their own; for any other caller the worker it names, which must be its
    own and open. An agent's timer without one would be a timer nothing
    ends."""
    caller = await caller_svc.current(session)
    if caller.is_person:
        if worker_id is not None:
            raise UnprocessableError(MessageCode.TIMER_WORKER_NOT_A_PERSONS)
        return None
    if worker_id is None:
        raise UnprocessableError(MessageCode.TIMER_WORKER_REQUIRED)
    # Imported here: task_leases imports the worker service, which ends a
    # closing worker's timers through this module.
    from mycelium_core.services.task_leases import resolve_holder

    holder = await resolve_holder(session, org_id=org_id, actor_id=actor_id, worker_id=worker_id)
    return holder.worker_id


async def _person_only(session: AsyncSession) -> None:
    """Correcting and deleting an entry are a person's: a model moving an
    interval of the person's billable time leaves nothing to check it
    against. A model adding a finished entry is the one exception, and it
    is recorded as the writer (``_writer``, docs/adr/0089). Pausing and
    resuming are not here: a model pauses its own worker's timer
    (:func:`pause_timer`)."""
    if not (await caller_svc.current(session)).is_person:
        raise ForbiddenError(MessageCode.AGENT_PERSON_ONLY)


async def _writer(
    session: AsyncSession, *, org_id: uuid.UUID
) -> tuple[str | None, uuid.UUID | None]:
    """Who is writing a manual entry into the person's time (docs/adr/0089).

    ``(None, None)`` for the person. A model (an agent, or a person's words
    turned into calls) writes it as the person's time and is recorded: its
    credential kind, and its assistant's identity when the credential is
    bound to one. The server itself has no reason to write past time and is
    refused. Which models may reach this call is the surface's decision (the
    ``time:log`` grant); this is what the entry says about who wrote it."""
    caller = await caller_svc.current(session)
    if caller.is_person:
        return None, None
    if not caller.is_model:
        raise ForbiddenError(MessageCode.AGENT_PERSON_ONLY)
    identity = await workers_svc.assistant_identity(
        session, org_id=org_id, token_id=caller.token_id
    )
    return caller.kind, identity


async def _stop_entry(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    entry: TimeEntry,
    memo: str | None = None,
    action: str = "stop",
) -> TimeEntry:
    ended = _now()
    # Bank the live segment (if running) on top of what previous
    # run-segments already accumulated. A paused entry has
    # ``resumed_at IS NULL`` so its frozen ``accumulated_seconds`` is the
    # final total. The billable figure is the active time, not the
    # wall-clock span ``ended - started_at`` (which now includes pauses).
    total = entry.accumulated_seconds
    if entry.resumed_at is not None:
        total += int((ended - entry.resumed_at).total_seconds())
    values: dict[str, Any] = {
        "ended_at": ended,
        "resumed_at": None,
        "accumulated_seconds": total,
        "duration_seconds": total,
    }
    if memo is not None:
        values["memo"] = memo
    await optimistic_update(
        session,
        TimeEntry,
        pk=entry.id,
        expected_version=entry.version,
        values=values,
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="time_entry",
        entity_id=entry.id,
        action=action,
    )
    return await _load_entry(session, org_id=org_id, entry_id=entry.id)


async def start_timer(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID | None = None,
    billable: bool | None = None,
    memo: str | None = None,
    note_id: uuid.UUID | None = None,
    parallel: bool = False,
    worker_id: uuid.UUID | None = None,
) -> TimeEntry:
    """A person's timer is serial by default: one running at a time, and
    starting it stops the previous serial one. ``parallel`` runs one of
    theirs alongside, stopping nothing. A person never times the same task
    twice at once (DB partial unique index -> TIMER_ALREADY_RUNNING).

    Any other caller times as ``worker_id``, whatever ``parallel`` says: it
    stops that worker's running timer, if any, and nothing of the person's.

    Proposal A: ``note_id`` (optional) records *in which work note* the
    time was logged. The note must be linked to a task; the billing
    task is derived from it (``task_id`` may be omitted, or must agree
    if both are given). The entry stores both ``task_id`` (billing
    rollup, NOT NULL) and ``note_id`` (provenance)."""
    await require_role(session, org_id, actor_id, Role.member)
    worker = await _timer_worker(session, org_id=org_id, actor_id=actor_id, worker_id=worker_id)
    task_id = await _resolve_billing_task(session, org_id=org_id, task_id=task_id, note_id=note_id)
    task = await get_task(session, org_id=org_id, task_id=task_id)
    if worker is not None:
        current = await _running_for_worker(session, worker_id=worker)
    elif not parallel:
        current = await running_serial(session, org_id=org_id, user_id=actor_id)
    else:
        current = None
    if current is not None:
        await _stop_entry(session, org_id=org_id, actor_id=actor_id, entry=current)
    rate, currency, client_billable = await _rate(session, task_id, agent=worker is not None)
    eff_billable = _effective_billable(billable, task, client_billable)
    started = _now()
    entry = TimeEntry(
        org_id=org_id,
        task_id=task_id,
        user_id=actor_id,
        started_at=started,
        ended_at=None,
        duration_seconds=None,
        # First active segment opens now; nothing banked yet.
        accumulated_seconds=0,
        resumed_at=started,
        source=TimeSource.timer,
        executor_kind=task.executor_kind,
        billable=eff_billable,
        rate_snapshot=rate,
        currency=currency,
        memo=memo,
        note_id=note_id,
        parallel=parallel or worker is not None,
        worker_id=worker,
    )
    await _open_entry(session, org_id=org_id, actor_id=actor_id, entry=entry, action="start")
    await _touch_actual_start(session, task_id, started)
    return entry


async def _open_entry(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    entry: TimeEntry,
    action: str,
) -> None:
    """Insert a running entry; a second running one where the partial
    unique indexes admit one only is TIMER_ALREADY_RUNNING."""
    try:
        async with session.begin_nested():
            session.add(entry)
            await session.flush()
    except IntegrityError as exc:
        raise DomainError(MessageCode.TIMER_ALREADY_RUNNING) from exc
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="time_entry",
        entity_id=entry.id,
        action=action,
    )


async def stop_timer(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID | None = None,
    memo: str | None = None,
    worker_id: uuid.UUID | None = None,
) -> TimeEntry:
    """Stop the person's running timer for ``task_id`` (a specific row), or
    their serial timer when ``task_id`` is omitted. Any other caller stops
    the running timer of ``worker_id``, and only that one."""
    await require_role(session, org_id, actor_id, Role.member)
    worker = await _timer_worker(session, org_id=org_id, actor_id=actor_id, worker_id=worker_id)
    if worker is not None:
        entry = await _running_for_worker(session, worker_id=worker, task_id=task_id)
    elif task_id is not None:
        entry = await running_for_task(session, org_id=org_id, user_id=actor_id, task_id=task_id)
    else:
        entry = await running_serial(session, org_id=org_id, user_id=actor_id)
    if entry is None:
        raise DomainError(MessageCode.NO_RUNNING_TIMER)
    return await _stop_entry(session, org_id=org_id, actor_id=actor_id, entry=entry, memo=memo)


async def end_for_workers(
    session: AsyncSession,
    *,
    worker_ids: Sequence[uuid.UUID],
    actor_id: uuid.UUID | None,
    at: dt.datetime | None,
) -> list[uuid.UUID]:
    """End the running timers of ``worker_ids``, whose worker or session has
    closed (docs/adr/0083). Returns the entries ended.

    ``at`` is when a close somebody asked for happened (``worker_close``, a
    session its host ended). None is a sweep's close, of an agent nobody
    heard from: the timer ends at its last sign of life, the later of its
    worker's and its session's ``last_seen_at``. A session's is refreshed
    when a turn starts, ends or blocks, so an agent that died mid-turn stops
    counting where that turn began. Never before the entry's own start: one
    with no sign of life after it counted nothing.

    One UPDATE that bumps the version, so a stop racing it either ends the
    entry first and leaves nothing here to match, or is refused by its own
    version check."""
    if not worker_ids:
        return []
    if at is None:
        session_seen = (
            select(AgentSession.last_seen_at)
            .where(AgentSession.id == AgentWorker.session_id)
            .scalar_subquery()
        )
        end = func.greatest(TimeEntry.started_at, AgentWorker.last_seen_at, session_seen)
    else:
        end = func.greatest(TimeEntry.started_at, at)
    # An agent's entry never holds a pause (``pause_timer`` ends it), so
    # ``resumed_at`` is its start; the
    # general form still banks a segment the way ``_stop_entry`` does.
    seconds = TimeEntry.accumulated_seconds + func.coalesce(
        cast(func.floor(func.extract("epoch", end - TimeEntry.resumed_at)), Integer), 0
    )
    ended = (
        await session.execute(
            update(TimeEntry)
            .where(
                TimeEntry.worker_id == AgentWorker.id,
                AgentWorker.id.in_(worker_ids),
                TimeEntry.ended_at.is_(None),
            )
            .values(
                ended_at=end,
                resumed_at=None,
                accumulated_seconds=seconds,
                duration_seconds=seconds,
                version=TimeEntry.version + 1,
            )
            .returning(TimeEntry.id, TimeEntry.org_id)
            .execution_options(synchronize_session=False)
        )
    ).all()
    for row in ended:
        await audit.log(
            session,
            org_id=row.org_id,
            actor_id=actor_id,
            entity="time_entry",
            entity_id=row.id,
            action="stop",
        )
    return [row.id for row in ended]


async def pause_timer(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID | None = None,
    worker_id: uuid.UUID | None = None,
) -> TimeEntry:
    """Pause a running timer. Targets the ``task_id`` timer, or the serial
    one when omitted; NO_RUNNING_TIMER if there is nothing to pause, and a
    second pause is a no-op that answers the same entry.

    A person's timer stays one entry: the live segment is banked into
    ``accumulated_seconds`` and ``resumed_at`` is cleared, so the elapsed
    freezes while the entry stays open and keeps its serial or per-task
    slot.

    Any other caller pauses the timer of ``worker_id``, its own, and never
    the person's. Its entry does not stay open: pausing ends it exactly as
    :func:`stop_timer` does, and :func:`resume_timer` starts the next one.
    An open entry stores only its active total, not its segments, so a
    paused agent entry would put its pause inside its interval, and the
    elapsed billing of agents (the union of their intervals per person and
    client, docs/adr/0083) would count another agent working during that
    pause as overlap. One entry per active stretch keeps every agent
    interval equal to its active time. With nothing running, the worker's
    latest ended entry (for ``task_id`` when given) is the no-op answer;
    a worker that never timed anything gets NO_RUNNING_TIMER."""
    await require_role(session, org_id, actor_id, Role.member)
    worker = await _timer_worker(session, org_id=org_id, actor_id=actor_id, worker_id=worker_id)
    if worker is not None:
        running = await _running_for_worker(session, worker_id=worker, task_id=task_id)
        if running is not None:
            return await _stop_entry(
                session, org_id=org_id, actor_id=actor_id, entry=running, action="pause"
            )
        latest = await _last_ended_for_worker(session, worker_id=worker, task_id=task_id)
        if latest is None:
            raise DomainError(MessageCode.NO_RUNNING_TIMER)
        return latest  # already paused (or stopped): idempotent
    if task_id is not None:
        entry = await running_for_task(session, org_id=org_id, user_id=actor_id, task_id=task_id)
    else:
        entry = await running_serial(session, org_id=org_id, user_id=actor_id)
    if entry is None:
        raise DomainError(MessageCode.NO_RUNNING_TIMER)
    if entry.resumed_at is None:
        return entry  # already paused: idempotent
    now = _now()
    banked = entry.accumulated_seconds + int((now - entry.resumed_at).total_seconds())
    await optimistic_update(
        session,
        TimeEntry,
        pk=entry.id,
        expected_version=entry.version,
        values={"accumulated_seconds": banked, "resumed_at": None},
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="time_entry",
        entity_id=entry.id,
        action="pause",
    )
    return await _load_entry(session, org_id=org_id, entry_id=entry.id)


async def resume_timer(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID | None = None,
    worker_id: uuid.UUID | None = None,
) -> TimeEntry:
    """Resume a paused timer. Targets the ``task_id`` timer, or the serial
    one when omitted; resuming a running timer is a no-op that answers it.

    A person's paused entry opens a new active segment (``resumed_at`` =
    now), so the elapsed ticks again from the banked total;
    NO_RUNNING_TIMER if they have no open entry.

    Any other caller resumes for ``worker_id``, its own: its pause ended the
    entry (:func:`pause_timer`), so resuming starts a new one from the
    worker's latest ended entry (for ``task_id`` when given), with its task,
    work note, billability, memo and rate snapshot, so a pause never
    reprices the work. A worker running a timer already gets it back
    unchanged; one with no ended entry to resume gets NO_RUNNING_TIMER."""
    await require_role(session, org_id, actor_id, Role.member)
    worker = await _timer_worker(session, org_id=org_id, actor_id=actor_id, worker_id=worker_id)
    if worker is not None:
        return await _resume_worker(
            session, org_id=org_id, actor_id=actor_id, worker=worker, task_id=task_id
        )
    if task_id is not None:
        entry = await running_for_task(session, org_id=org_id, user_id=actor_id, task_id=task_id)
    else:
        entry = await running_serial(session, org_id=org_id, user_id=actor_id)
    if entry is None:
        raise DomainError(MessageCode.NO_RUNNING_TIMER)
    if entry.resumed_at is not None:
        return entry  # already running: idempotent
    await optimistic_update(
        session,
        TimeEntry,
        pk=entry.id,
        expected_version=entry.version,
        values={"resumed_at": _now()},
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="time_entry",
        entity_id=entry.id,
        action="resume",
    )
    return await _load_entry(session, org_id=org_id, entry_id=entry.id)


async def _resume_worker(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    worker: uuid.UUID,
    task_id: uuid.UUID | None,
) -> TimeEntry:
    """An agent's resume (:func:`resume_timer`)."""
    running = await _running_for_worker(session, worker_id=worker, task_id=task_id)
    if running is not None:
        return running  # already running: idempotent
    previous = await _last_ended_for_worker(session, worker_id=worker, task_id=task_id)
    if previous is None:
        raise DomainError(MessageCode.NO_RUNNING_TIMER)
    # A new entry is a start on that task, so it meets what a start meets:
    # a task that is gone (deleted, or out of the caller's reach) is
    # refused here as start_timer refuses it, and no billable time opens
    # on it.
    await get_task(session, org_id=org_id, task_id=previous.task_id)
    # A worker is serial: resuming one task's timer while it times another
    # stops that one, as starting a timer does.
    current = await _running_for_worker(session, worker_id=worker)
    if current is not None:
        await _stop_entry(session, org_id=org_id, actor_id=actor_id, entry=current)
    started = _now()
    entry = TimeEntry(
        org_id=org_id,
        task_id=previous.task_id,
        user_id=actor_id,
        started_at=started,
        ended_at=None,
        duration_seconds=None,
        accumulated_seconds=0,
        resumed_at=started,
        source=TimeSource.timer,
        executor_kind=previous.executor_kind,
        billable=previous.billable,
        rate_snapshot=previous.rate_snapshot,
        currency=previous.currency,
        memo=previous.memo,
        note_id=previous.note_id,
        parallel=True,
        worker_id=worker,
    )
    await _open_entry(session, org_id=org_id, actor_id=actor_id, entry=entry, action="resume")
    return entry


async def add_manual_entry(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID | None = None,
    started_at: dt.datetime,
    ended_at: dt.datetime | None = None,
    duration_seconds: int | None = None,
    billable: bool | None = None,
    memo: str | None = None,
    note_id: uuid.UUID | None = None,
) -> TimeEntry:
    await require_role(session, org_id, actor_id, Role.member)
    entered_by_kind, entered_by = await _writer(session, org_id=org_id)
    task_id = await _resolve_billing_task(session, org_id=org_id, task_id=task_id, note_id=note_id)
    task = await get_task(session, org_id=org_id, task_id=task_id)
    if ended_at is not None:
        if ended_at <= started_at:
            raise DomainError(MessageCode.TIME_ENTRY_INVALID)
        seconds = int((ended_at - started_at).total_seconds())
    elif duration_seconds is not None and duration_seconds > 0:
        seconds = duration_seconds
        ended_at = started_at + dt.timedelta(seconds=seconds)
    else:
        raise DomainError(MessageCode.TIME_ENTRY_INVALID)
    rate, currency, client_billable = await _rate(session, task_id)
    eff_billable = _effective_billable(billable, task, client_billable)
    entry = TimeEntry(
        org_id=org_id,
        task_id=task_id,
        user_id=actor_id,
        started_at=started_at,
        ended_at=ended_at,
        duration_seconds=seconds,
        # Manual entries are finalized single segments (never paused):
        # the banked total equals the duration.
        accumulated_seconds=seconds,
        resumed_at=None,
        source=TimeSource.manual,
        executor_kind=task.executor_kind,
        billable=eff_billable,
        rate_snapshot=rate,
        currency=currency,
        memo=memo,
        note_id=note_id,
        entered_by_kind=entered_by_kind,
        entered_by=entered_by,
    )
    session.add(entry)
    await session.flush()
    await _touch_actual_start(session, task_id, started_at)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="time_entry",
        entity_id=entry.id,
        action="manual",
    )
    return entry


def tasks_carrying(tag_id: uuid.UUID) -> Select[tuple[uuid.UUID]]:
    """The ids of the tasks carrying ``tag_id``: what "scoped to a client" or
    "to a project" means for every time read and for the work digest. A task
    carries its one client and its one project as tags (docs/adr/0003), so
    the membership is the tag itself, not a walk from project to client."""
    return select(TaskTag.task_id).where(TaskTag.tag_id == tag_id)


async def list_entries(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    start_from: dt.datetime | None = None,
    start_to: dt.datetime | None = None,
    billable: bool | None = None,
    client_tag_id: uuid.UUID | None = None,
    project_tag_id: uuid.UUID | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[TimeEntry]:
    """The entries the caller may read (``services.economics``): an owner
    every person's, narrowed by ``user_id`` if given; anyone else their
    own, and a ``user_id`` naming somebody else is refused. The filters are
    those of :func:`_select_entries`."""
    return await _select_entries(
        session,
        org_id=org_id,
        task_id=task_id,
        user_id=await economics.time_owner_filter(
            session, org_id=org_id, actor_id=actor_id, user_id=user_id
        ),
        start_from=start_from,
        start_to=start_to,
        billable=billable,
        client_tag_id=client_tag_id,
        project_tag_id=project_tag_id,
        limit=limit,
        offset=offset,
    )


async def _select_entries(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    start_from: dt.datetime | None = None,
    start_to: dt.datetime | None = None,
    billable: bool | None = None,
    client_tag_id: uuid.UUID | None = None,
    project_tag_id: uuid.UUID | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[TimeEntry]:
    """Newest first. ``limit`` paginates the recency list; the report
    aggregation calls without a limit (order is irrelevant there).

    ``client_tag_id`` / ``project_tag_id`` scope the list to entries
    whose task carries the given client / project tag — same semantics
    as the report filters, applied at the database level so pagination
    counts the filtered rows rather than the unfiltered window."""
    stmt = select(TimeEntry)
    if task_id is not None:
        stmt = stmt.where(TimeEntry.task_id == task_id)
    if user_id is not None:
        stmt = stmt.where(TimeEntry.user_id == user_id)
    if start_from is not None:
        stmt = stmt.where(TimeEntry.started_at >= start_from)
    if start_to is not None:
        stmt = stmt.where(TimeEntry.started_at < start_to)
    if billable is not None:
        stmt = stmt.where(TimeEntry.billable.is_(billable))
    for tag_id in (client_tag_id, project_tag_id):
        if tag_id is None:
            continue
        stmt = stmt.where(TimeEntry.task_id.in_(tasks_carrying(tag_id)))
    stmt = stmt.order_by(TimeEntry.started_at.desc(), TimeEntry.id.desc())
    if limit is not None:
        stmt = stmt.offset(offset).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


def check_interval(started_at: dt.datetime, ended_at: dt.datetime | None) -> None:
    if ended_at is not None and ended_at <= started_at:
        raise DomainError(MessageCode.TIME_ENTRY_INVALID)


async def update_entry(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    entry_id: uuid.UUID,
    expected_version: int,
    values: dict[str, Any],
) -> int:
    """Correct an entry. Beyond memo/billable a user can:

    - ``task_id``: reassign the entry to another task (transitively
      changing its project/client). The new task must exist in the
      tenant, else NotFoundError TASK_NOT_FOUND.
    - ``note_id``: set / clear (explicit ``None``) the work note this
      time was logged in. Preserved when the key is absent. When set,
      the same Proposal A consistency rule as start/create applies: the
      note must exist in-org (NOTE_NOT_FOUND) and be linked to a task,
      and that task must agree with the entry's (final) billing task,
      else DOMAIN_ERROR.
    - ``started_at`` / ``ended_at``: adjust the interval if the timer
      was started late / never stopped. The final interval must be
      open-ended (still running) or have ``ended_at > started_at``,
      else DomainError TIME_ENTRY_INVALID. ``duration_seconds`` is
      recomputed from the final start/end (None while running).

    One cohesive write under the existing optimistic version guard."""
    if not values or set(values) - _UPDATABLE:
        raise DomainError(MessageCode.DOMAIN_ERROR)
    await require_role(session, org_id, actor_id, Role.member)
    await _person_only(session)
    # Through the reader's check: what a member may not read, it may not
    # correct either, and it is not found the same way.
    entry = await get_entry(session, org_id=org_id, actor_id=actor_id, entry_id=entry_id)

    patch = dict(values)
    touches_interval = "started_at" in patch or "ended_at" in patch
    new_task: Task | None = None
    if "task_id" in patch:
        # Validates same-tenant existence (RLS scopes the lookup);
        # raises NotFoundError(TASK_NOT_FOUND) if absent. Hold on to
        # the resolved Task so we can re-snapshot rate/currency below.
        new_task = await get_task(session, org_id=org_id, task_id=patch["task_id"])
    # Proposal A invariant after the patch: the *effective* note_id
    # (the new one if set, the stored one if untouched, none if cleared)
    # must be linked to the *effective* billing task (the reassigned one
    # if patched, else the stored task_id). This rejects both linking an
    # inconsistent note AND reassigning the task out from under a note
    # that is still attached. Clearing the note (explicit None) needs no
    # check. Note existence/linkage (NOTE_NOT_FOUND /
    # NOTE_NOT_LINKED_TO_TASK) is validated by _task_id_for_note.
    final_task_id = patch.get("task_id", entry.task_id)
    eff_note_id = patch["note_id"] if "note_id" in patch else entry.note_id
    if eff_note_id is not None:
        note_task = await _task_id_for_note(session, org_id=org_id, note_id=eff_note_id)
        if note_task != final_task_id:
            raise DomainError(MessageCode.DOMAIN_ERROR)
    if touches_interval:
        new_started = patch.get("started_at", entry.started_at)
        # ended_at explicitly in the patch wins (including an explicit
        # None to "un-stop"); otherwise the stored value is kept.
        new_ended = patch["ended_at"] if "ended_at" in patch else entry.ended_at
        check_interval(new_started, new_ended)
        patch["started_at"] = new_started
        patch["ended_at"] = new_ended
        patch["duration_seconds"] = (
            None if new_ended is None else int((new_ended - new_started).total_seconds())
        )
        # A manual interval correction collapses the entry to one
        # contiguous segment: the explicit [start, end] overrides any
        # prior pause banking. Un-stopping (ended None) reopens a live
        # segment running from new_started; finalizing banks the whole
        # interval (accumulated == duration).
        patch["accumulated_seconds"] = 0 if new_ended is None else patch["duration_seconds"]
        patch["resumed_at"] = new_started if new_ended is None else None

    # Re-snapshot billing when the entry moves to a different task OR
    # when ``billable`` is explicitly toggled. Moving an entry to a task
    # under a different client must follow the chain (a Kiwi entry
    # reassigned to a non-billable internal task is now non-billable
    # and earns 0 EUR; the reverse mistake also self-corrects). The
    # snapshot is overwritten — this is a correction, not history.
    if new_task is not None or "billable" in patch:
        snapshot_task = new_task or await get_task(session, org_id=org_id, task_id=entry.task_id)
        rate, currency, client_billable = await _rate(
            session, snapshot_task.id, agent=entry.worker_id is not None
        )
        # When the user explicitly toggles billable in this patch, that
        # value is the override; otherwise let _effective_billable walk
        # the chain (task.billable -> client.default_billable). Passing
        # the stored ``entry.billable`` as the explicit would pin the
        # final value and defeat the whole point of re-snapshotting.
        explicit = patch["billable"] if "billable" in patch else None
        patch["rate_snapshot"] = rate
        patch["currency"] = currency
        patch["billable"] = _effective_billable(explicit, snapshot_task, client_billable)

    new_version = await optimistic_update(
        session,
        TimeEntry,
        pk=entry_id,
        expected_version=expected_version,
        values=patch,
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="time_entry",
        entity_id=entry_id,
        action="update",
        diff={k: str(v) for k, v in patch.items()},
    )
    return new_version


async def delete_entry(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    entry_id: uuid.UUID,
) -> None:
    await require_role(session, org_id, actor_id, Role.member)
    await _person_only(session)
    e = await get_entry(session, org_id=org_id, actor_id=actor_id, entry_id=entry_id)
    await session.delete(e)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="time_entry",
        entity_id=entry_id,
        action="delete",
    )


def _amount(seconds: int, rate: Decimal | None) -> Decimal:
    if rate is None:
        return Decimal(0)
    return (Decimal(seconds) / Decimal(3600) * rate).quantize(Decimal("0.01"))


class AgentMode(enum.StrEnum):
    """How a report counts agents' time (docs/adr/0083): ``elapsed``, the
    union of a person's agents' intervals per client, or their ``sum``."""

    elapsed = "elapsed"
    sum = "sum"


_US = dt.timedelta(microseconds=1)
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


def _union_shares(entries: Sequence[TimeEntry]) -> dict[uuid.UUID, int]:
    """Each entry's whole-second share of the union of ``entries``.

    At each instant covered by k entries each gets 1/k of it, and an
    entry's share is its duration scaled by the fraction of its interval
    so earned: a lone entry keeps its duration. The fractions are then
    apportioned to whole seconds by largest remainder, ties by id, so the
    shares add up to the rounded union exactly and every report stays a
    sum of integers whatever axis or day it cuts the entries by."""
    # A report reads completed entries only, so every one has an end.
    spans = [
        (e, (e.started_at - _EPOCH) // _US, ((e.ended_at or e.started_at) - _EPOCH) // _US)
        for e in entries
    ]
    starts: dict[int, list[uuid.UUID]] = {}
    ends: dict[int, list[uuid.UUID]] = {}
    for e, a, b in spans:
        if b > a:  # an entry that ended where it started covers nothing
            starts.setdefault(a, []).append(e.id)
            ends.setdefault(b, []).append(e.id)
    points = sorted(starts.keys() | ends.keys())
    covered: dict[uuid.UUID, Fraction] = {e.id: Fraction(0) for e, _, _ in spans}
    active: set[uuid.UUID] = set()
    # The last point ends every entry still open, so no piece follows it.
    for here, after in itertools.pairwise(points):
        active.difference_update(ends.get(here, ()))
        active.update(starts.get(here, ()))
        if active:
            piece = Fraction(after - here, len(active))
            for eid in active:
                covered[eid] += piece
    exact = {
        e.id: Fraction(e.duration_seconds or 0) * covered[e.id] / (b - a) if b > a else Fraction(0)
        for e, a, b in spans
    }
    shares = {eid: int(x) for eid, x in exact.items()}
    left = int(sum(exact.values()) + Fraction(1, 2)) - sum(shares.values())
    by_remainder = sorted(exact, key=lambda eid: (shares[eid] - exact[eid], str(eid)))
    for eid in by_remainder[:left]:
        shares[eid] += 1
    return shares


async def _seconds_resolver(
    session: AsyncSession, entries: Sequence[TimeEntry], agent_mode: AgentMode
) -> Callable[[TimeEntry], int]:
    """``seconds_for``: the seconds an entry counts for in a report. The
    person's entries count their duration. In ``elapsed`` mode an agent's
    entry counts its share of the union of its person's agents' entries
    for the same client, billable apart from non-billable, among the
    entries of the report (docs/adr/0083); in ``sum`` mode its duration."""
    shares: dict[uuid.UUID, int] = {}
    if agent_mode is AgentMode.elapsed:
        agents = [e for e in entries if e.worker_id is not None]
        client = await _structural_keys(session, list({e.task_id for e in agents}), TagKind.client)
        groups: dict[tuple[uuid.UUID, uuid.UUID | None, bool], list[TimeEntry]] = {}
        for e in agents:
            tag = client.get(e.task_id)
            groups.setdefault((e.user_id, tag[0] if tag else None, e.billable), []).append(e)
        for group in groups.values():
            shares.update(_union_shares(group))

    def seconds_for(e: TimeEntry) -> int:
        return shares.get(e.id, e.duration_seconds or 0)

    return seconds_for


async def _generic_keys(
    session: AsyncSession,
    task_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, list[tuple[uuid.UUID, str]]]:
    """``task_id -> [(tag_id, name)]`` for the free-form facets. Generic
    tags are many-to-many by design, so this fan-out is intentional and
    the axis is deliberately not restricted to one row per task (unlike
    ``_structural_keys``)."""
    if not task_ids:
        return {}
    rows = (
        await session.execute(
            select(TaskTag.task_id, Tag.id, Tag.name)
            .join(Tag, Tag.id == TaskTag.tag_id)
            .where(TaskTag.task_id.in_(task_ids), Tag.kind == TagKind.generic)
            .order_by(Tag.id)
        )
    ).all()
    out: dict[uuid.UUID, list[tuple[uuid.UUID, str]]] = {}
    for task_id, tag_id, name in rows:
        out.setdefault(task_id, []).append((tag_id, name))
    return out


async def _structural_keys(
    session: AsyncSession,
    task_ids: Sequence[uuid.UUID],
    kind: TagKind,
) -> dict[uuid.UUID, tuple[uuid.UUID, str]]:
    """``task_id -> (tag_id, name)`` for the task's ONE tag of a
    structural kind (docs/adr/0003: a task carries exactly one client
    and exactly one project). A task with none is simply absent from the
    mapping and reports under the "unassigned" bucket.

    A second row of the same kind is refused, not narrowed. Money is
    computed off this: three different tie-breaks used to decide which
    row was "the" one (``order_by(Tag.id).limit(1)`` here, an unordered
    ``limit(1)`` in notes, "lowest tag_id" in migration 0016's
    downgrade), so the same corrupt task could bill to a different
    client depending on which read you asked. There is exactly one row
    to read; anything else is data corruption and must surface as such.
    """
    if not task_ids:
        return {}
    rows = (
        await session.execute(
            select(TaskTag.task_id, Tag.id, Tag.name)
            .join(Tag, Tag.id == TaskTag.tag_id)
            .where(TaskTag.task_id.in_(list(task_ids)), Tag.kind == kind)
        )
    ).all()
    out: dict[uuid.UUID, tuple[uuid.UUID, str]] = {}
    for task_id, tag_id, name in rows:
        if task_id in out:
            raise DomainError(
                MessageCode.TAG_MULTIPLE_CLIENTS
                if kind is TagKind.client
                else MessageCode.TAG_MULTIPLE_PROJECTS
            )
        out[task_id] = (tag_id, name)
    return out


async def _report_entries(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    start_from: dt.datetime | None,
    start_to: dt.datetime | None,
    billable: bool | None,
    executor_kind: ExecKind | None,
    client_tag_id: uuid.UUID | None,
    project_tag_id: uuid.UUID | None,
    user_id: uuid.UUID | None = None,
) -> list[TimeEntry]:
    """The population every time aggregation reports over: completed
    entries only (a running timer has no ``duration_seconds`` yet, so it
    contributes nothing and must not create an empty bucket).

    ``user_id``, ``billable`` and ``client_tag_id`` /
    ``project_tag_id`` are pushed down to ``_select_entries``, which
    applies the tags as the same task-carries-the-tag subquery the
    report used to run in python after the fact — one filter
    implementation instead of two that must be kept in agreement.
    ``executor_kind`` stays in python: it is denormalized onto the entry
    at creation (the task's kind at that time), so filtering it needs no
    join and adding a column knob to the paginated ``list_entries`` for
    a reporting-only filter would widen that contract for nothing."""
    entries = await _select_entries(
        session,
        org_id=org_id,
        user_id=user_id,
        start_from=start_from,
        start_to=start_to,
        billable=billable,
        client_tag_id=client_tag_id,
        project_tag_id=project_tag_id,
    )
    entries = [e for e in entries if e.duration_seconds is not None]
    if executor_kind is not None:
        entries = [e for e in entries if e.executor_kind is executor_kind]
    return entries


async def _rate_resolvers(
    session: AsyncSession, entries: Sequence[TimeEntry]
) -> tuple[Callable[[TimeEntry], Decimal | None], Callable[[TimeEntry], str]]:
    """``(rate_for, currency_for)`` for a batch of entries: the money
    lookup every aggregation bills off, resolved once for the batch.

    rate_snapshot is set when the entry is created/edited; entries
    created when the client had no ``hourly_rate`` (or no client) have
    NULL or ZERO snapshots that historically rendered as 0 EUR even
    after the rate was later configured. Backfill the missing rates
    LIVE from the current task -> project -> client lookup, without
    mutating history: snapshot semantics ("the rate at the time of
    the entry") only apply when the snapshot is a real positive
    number. NULL / 0 mean "no rate was captured" (the explicit-free
    case is rare and indistinguishable from "didn't know yet"; the
    live rate is the most accurate available value either way).
    """
    live_rates: dict[tuple[uuid.UUID, bool], tuple[Decimal | None, str]] = {}
    needing_live = {
        (e.task_id, e.worker_id is not None)
        for e in entries
        if e.billable and (e.rate_snapshot is None or e.rate_snapshot <= 0)
    }
    for tid, agent in needing_live:
        r, cur, _ = await _rate(session, tid, agent=agent)
        live_rates[(tid, agent)] = (r, cur)

    def rate_for(e: TimeEntry) -> Decimal | None:
        if e.rate_snapshot is not None and e.rate_snapshot > 0:
            return e.rate_snapshot
        return live_rates.get((e.task_id, e.worker_id is not None), (None, "EUR"))[0]

    def currency_for(e: TimeEntry) -> str:
        if e.rate_snapshot is not None and e.rate_snapshot > 0:
            return e.currency
        live = live_rates.get((e.task_id, e.worker_id is not None))
        return live[1] if live else e.currency

    return rate_for, currency_for


# ``entry -> [(bucket key, label)]``. A list because one axis (generic)
# legitimately fans an entry out over several buckets; every other axis
# returns exactly one pair.
BucketFn = Callable[[TimeEntry], list[tuple[str | None, str | None]]]


async def _bucketer(
    session: AsyncSession, entries: Sequence[TimeEntry], group_by: ReportGroup
) -> BucketFn:
    """Pre-resolve the label maps for ``group_by`` (batched by id, no
    N+1) and return the entry -> buckets mapping.

    ONE implementation of the grouping semantics, shared by every
    aggregation over the same entries (``report``, ``daily_report``).
    The alternative — each aggregation inlining its own if/elif — is how
    the client/project double-count documented below survived: a fan-out
    that is correct on one axis is a money bug on another, and a copy
    only gets fixed where someone looked."""
    if group_by in (ReportGroup.user, ReportGroup.task):
        is_user = group_by is ReportGroup.user
        labels: dict[uuid.UUID, str] = {}
        if is_user:
            ids = {e.user_id for e in entries}
            if ids:
                labels = {
                    uid: email
                    for uid, email in (
                        await session.execute(select(User.id, User.email).where(User.id.in_(ids)))
                    ).all()
                }
        else:
            ids = {e.task_id for e in entries}
            if ids:
                labels = {
                    tid: title
                    for tid, title in (
                        await session.execute(select(Task.id, Task.title).where(Task.id.in_(ids)))
                    ).all()
                }

        def by_entity(e: TimeEntry) -> list[tuple[str | None, str | None]]:
            ent_id = e.user_id if is_user else e.task_id
            return [(str(ent_id), labels.get(ent_id))]

        return by_entity

    if group_by is ReportGroup.task_memo:
        # Phases within a task: one row per (task, memo). The memo
        # ("design", "review", "meeting", ...) is the entry's free-text
        # note. An empty / whitespace-only / NULL memo collapses into
        # the task's no-comment bucket (label = the task title alone).
        # Grouping is case-sensitive with surrounding whitespace trimmed:
        # intentional capitalization is preserved, accidental spaces do
        # not fork a label. The unit-separator (\x1f) keeps the composite
        # key collision-free regardless of memo content.
        memo_task_ids = {e.task_id for e in entries}
        memo_titles: dict[uuid.UUID, str] = {}
        if memo_task_ids:
            memo_titles = {
                tid: title
                for tid, title in (
                    await session.execute(
                        select(Task.id, Task.title).where(Task.id.in_(memo_task_ids))
                    )
                ).all()
            }

        def by_task_memo(e: TimeEntry) -> list[tuple[str | None, str | None]]:
            memo = (e.memo or "").strip()
            title = memo_titles.get(e.task_id)
            return [(f"{e.task_id}\x1f{memo}", f"{title} · {memo}" if memo else title)]

        return by_task_memo

    if group_by is ReportGroup.generic:
        # Free-form facets are many-to-many, so an entry legitimately
        # lands in every generic bucket its task carries and the column
        # total exceeds the time actually tracked. That is what this axis
        # means; it is NOT the case for client/project below.
        generic_map = await _generic_keys(session, [e.task_id for e in entries])

        def by_generic(e: TimeEntry) -> list[tuple[str | None, str | None]]:
            tags = generic_map.get(e.task_id, [])
            if not tags:
                return [(None, None)]
            # Rates are applied by the caller from ``_rate_resolvers``,
            # uniformly for every axis — the tag aggregation used to read
            # e.rate_snapshot directly, bypassing the fix that backfills
            # NULL / zero snapshots with the current task -> client rate.
            # With the rate lookup outside the bucketing that bypass is
            # no longer expressible.
            return [(str(tag_id), name) for tag_id, name in tags]

        return by_generic

    # Client and project are structural: exactly one of each per task
    # (docs/adr/0003), so each entry's duration is booked ONCE. This
    # used to fan out like the generic axis and bump the FULL entry
    # duration per tag of the kind, so a task carrying a stray second
    # client tag counted its whole time twice: group_by='client'
    # reported 1,112,725 s / EUR 18,792.14 in production against a
    # ground truth of 1,110,693 s / EUR 18,756.86.
    kind = TagKind.client if group_by is ReportGroup.client else TagKind.project
    structural_map = await _structural_keys(session, [e.task_id for e in entries], kind)

    def by_structural(e: TimeEntry) -> list[tuple[str | None, str | None]]:
        tag = structural_map.get(e.task_id)
        if tag is None:
            return [(None, None)]
        return [(str(tag[0]), tag[1])]

    return by_structural


async def report(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    group_by: ReportGroup,
    start_from: dt.datetime | None = None,
    start_to: dt.datetime | None = None,
    billable: bool | None = None,
    executor_kind: ExecKind | None = None,
    client_tag_id: uuid.UUID | None = None,
    project_tag_id: uuid.UUID | None = None,
    agent_mode: AgentMode = AgentMode.elapsed,
) -> list[ReportRow]:
    """Aggregate completed entries (running timers excluded). Amount
    sums only billable entries that carry a rate snapshot. ``client_tag_id``
    / ``project_tag_id`` scope the report to entries whose task carries the
    given client / project tag."""
    # Everyone's entries for an owner, the caller's own for anyone else
    # (``services.economics``); a guest reads its own time like a member.
    entries = await _report_entries(
        session,
        org_id=org_id,
        start_from=start_from,
        start_to=start_to,
        billable=billable,
        executor_kind=executor_kind,
        client_tag_id=client_tag_id,
        project_tag_id=project_tag_id,
        user_id=await economics.time_owner_filter(session, org_id=org_id, actor_id=actor_id),
    )
    rate_for, currency_for = await _rate_resolvers(session, entries)
    seconds_for = await _seconds_resolver(session, entries, agent_mode)
    bucket = await _bucketer(session, entries, group_by)

    # acc key -> [label, seconds, billable_seconds, amount, currency]
    acc: dict[str | None, list[Any]] = {}
    for e in entries:
        seconds = seconds_for(e)
        rate = rate_for(e)
        currency = currency_for(e)
        for key, label in bucket(e):
            slot = acc.setdefault(key, [label, 0, 0, Decimal(0), currency])
            slot[1] += seconds
            if e.billable:
                slot[2] += seconds
                slot[3] += _amount(seconds, rate)

    rows = [
        ReportRow(
            key=k,
            label=v[0],
            seconds=v[1],
            billable_seconds=v[2],
            amount=v[3],
            currency=v[4],
        )
        for k, v in acc.items()
    ]
    rows.sort(key=lambda r: (r.label or "", r.key or ""))
    return rows


@dataclass(frozen=True)
class DailyReportRow:
    day: dt.date
    key: str | None
    label: str | None
    seconds: int
    billable_seconds: int
    amount: Decimal
    currency: str


async def daily_report(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    group_by: ReportGroup,
    start_from: dt.datetime | None = None,
    start_to: dt.datetime | None = None,
    billable: bool | None = None,
    executor_kind: ExecKind | None = None,
    client_tag_id: uuid.UUID | None = None,
    project_tag_id: uuid.UUID | None = None,
    tz: str | None = None,
    agent_mode: AgentMode = AgentMode.elapsed,
) -> list[DailyReportRow]:
    """``report()`` split by calendar day: same population, same filters,
    same bucket keys, aggregated over (day, bucket) instead of bucket.
    Summing a bucket's rows over the days reproduces exactly the
    ``report()`` row for the same arguments (both walk the same entries
    through the same ``_bucketer``).

    An entry is attributed WHOLLY to the day it STARTED on, in ``tz``: it
    is never split across midnight. That is the only attribution
    consistent with the window filters, since ``start_from`` /
    ``start_to`` also select on ``started_at`` — splitting would let a
    22:00-to-01:00 entry put time on a day the very same filters exclude,
    so a per-day chart would not add up to the report beside it.

    ``tz`` is an IANA name (default UTC) and is validated, not coerced:
    an unknown zone raises ``USER_TIMEZONE_INVALID`` rather than silently
    bucketing by UTC and handing the SPA a chart shifted by hours with no
    signal that its parameter was ignored.

    Rows exist only for (day, bucket) pairs with tracked time; the caller
    zero-fills the gaps over whatever range it drew, so the payload is
    proportional to the data and not to the window. Sorted by day asc,
    then seconds desc (the day's dominant bucket first), then label."""
    # Validate first: a bad zone must fail before any query runs.
    zone = resolve_tz(normalize_timezone(tz))
    # Same population as ``report``: everyone's for an owner, the caller's
    # own for anyone else (``services.economics``).
    entries = await _report_entries(
        session,
        org_id=org_id,
        start_from=start_from,
        start_to=start_to,
        billable=billable,
        executor_kind=executor_kind,
        client_tag_id=client_tag_id,
        project_tag_id=project_tag_id,
        user_id=await economics.time_owner_filter(session, org_id=org_id, actor_id=actor_id),
    )
    rate_for, currency_for = await _rate_resolvers(session, entries)
    seconds_for = await _seconds_resolver(session, entries, agent_mode)
    bucket = await _bucketer(session, entries, group_by)

    # (day, key) -> [label, seconds, billable_seconds, amount, currency]
    acc: dict[tuple[dt.date, str | None], list[Any]] = {}
    for e in entries:
        started = e.started_at
        if started.tzinfo is None:
            # The column is TIMESTAMPTZ, but some drivers/paths hand back
            # a naive value; those are UTC instants, and attaching UTC
            # here keeps ``astimezone`` from re-reading them as local.
            started = started.replace(tzinfo=dt.UTC)
        day = started.astimezone(zone).date()
        seconds = seconds_for(e)
        rate = rate_for(e)
        currency = currency_for(e)
        for key, label in bucket(e):
            slot = acc.setdefault((day, key), [label, 0, 0, Decimal(0), currency])
            slot[1] += seconds
            if e.billable:
                slot[2] += seconds
                slot[3] += _amount(seconds, rate)

    rows = [
        DailyReportRow(
            day=day,
            key=key,
            label=v[0],
            seconds=v[1],
            billable_seconds=v[2],
            amount=v[3],
            currency=v[4],
        )
        for (day, key), v in acc.items()
    ]
    rows.sort(key=lambda r: (r.day, -r.seconds, r.label or "", r.key or ""))
    return rows


@dataclass(frozen=True)
class TaskContext:
    """Resolved task -> project tag -> client tag -> client profile
    chain, used to enrich TimeEntryOut and the per-task report without
    per-row queries."""

    task_title: str | None = None
    project_tag_id: uuid.UUID | None = None
    project_name: str | None = None
    client_tag_id: uuid.UUID | None = None
    client_name: str | None = None
    client_timezone: str | None = None


_EMPTY_CONTEXT = TaskContext()


async def resolve_task_contexts(
    session: AsyncSession, task_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, TaskContext]:
    """Batched task -> context resolver: a fixed, small number of
    queries regardless of how many tasks/entries (no N+1). The project
    tag is the task's one project tag (``_structural_keys``, the same
    read ``_rate`` bills off), then ProjectProfile.client_tag_id, then
    the client tag's name and ClientProfile.timezone."""
    ids = list({t for t in task_ids})
    if not ids:
        return {}
    titles: dict[uuid.UUID, str | None] = {
        tid: title
        for tid, title in (
            await session.execute(select(Task.id, Task.title).where(Task.id.in_(ids)))
        ).all()
    }
    proj_by_task = await _structural_keys(session, ids, TagKind.project)

    project_tag_ids = list({p[0] for p in proj_by_task.values()})
    client_by_project: dict[uuid.UUID, uuid.UUID] = {}
    if project_tag_ids:
        for ptag, ctag in (
            await session.execute(
                select(ProjectProfile.tag_id, ProjectProfile.client_tag_id).where(
                    ProjectProfile.tag_id.in_(project_tag_ids),
                    ProjectProfile.client_tag_id.is_not(None),
                )
            )
        ).all():
            client_by_project[ptag] = ctag

    client_tag_ids = list(set(client_by_project.values()))
    client_name: dict[uuid.UUID, str] = {}
    client_tz: dict[uuid.UUID, str | None] = {}
    if client_tag_ids:
        client_name = {
            cid: name
            for cid, name in (
                await session.execute(select(Tag.id, Tag.name).where(Tag.id.in_(client_tag_ids)))
            ).all()
        }
        client_tz = {
            cid: tz
            for cid, tz in (
                await session.execute(
                    select(ClientProfile.tag_id, ClientProfile.timezone).where(
                        ClientProfile.tag_id.in_(client_tag_ids)
                    )
                )
            ).all()
        }

    out: dict[uuid.UUID, TaskContext] = {}
    for tid in ids:
        proj = proj_by_task.get(tid)
        ptag = proj[0] if proj else None
        ctag = client_by_project.get(ptag) if ptag is not None else None
        out[tid] = TaskContext(
            task_title=titles.get(tid),
            project_tag_id=ptag,
            project_name=proj[1] if proj else None,
            client_tag_id=ctag,
            client_name=client_name.get(ctag) if ctag is not None else None,
            client_timezone=client_tz.get(ctag) if ctag is not None else None,
        )
    return out


async def context_for_entry(session: AsyncSession, entry: TimeEntry) -> TaskContext:
    """Single-entry convenience over ``resolve_task_contexts`` (used by
    the start/stop/get/patch endpoints, which return one entry)."""
    ctxs = await resolve_task_contexts(session, [entry.task_id])
    return ctxs.get(entry.task_id, _EMPTY_CONTEXT)


async def resolve_note_titles(
    session: AsyncSession, note_ids: Sequence[uuid.UUID | None]
) -> dict[uuid.UUID, str | None]:
    """Batched note-id -> title for the entries list / report drill-down
    (Proposal A: show *in which work note* time was logged). One query
    regardless of how many entries (no N+1); RLS scopes to the org so a
    cross-org note id simply resolves to no title. Soft-deleted notes
    still resolve their title (the entry's provenance is historical)."""
    ids = list({i for i in note_ids if i is not None})
    if not ids:
        return {}
    return {
        nid: title
        for nid, title in (
            await session.execute(select(Note.id, Note.title).where(Note.id.in_(ids)))
        ).all()
    }


async def resolve_writer_handles(
    session: AsyncSession, identity_ids: Sequence[uuid.UUID | None]
) -> dict[uuid.UUID, str]:
    """Batched identity -> handle for the assistants that wrote entries
    (docs/adr/0089), so a list shows who wrote each one without N+1."""
    ids = list({i for i in identity_ids if i is not None})
    if not ids:
        return {}
    return {
        iid: handle
        for iid, handle in (
            await session.execute(select(Identity.id, Identity.handle).where(Identity.id.in_(ids)))
        ).all()
    }


@dataclass(frozen=True)
class TaskTimeReportRow:
    task_id: uuid.UUID
    task_title: str | None
    project_tag_id: uuid.UUID | None
    project_name: str | None
    client_tag_id: uuid.UUID | None
    client_name: str | None
    client_timezone: str | None
    total_seconds: int
    billable_seconds: int
    entry_count: int


async def task_report(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    start_from: dt.datetime | None = None,
    start_to: dt.datetime | None = None,
    billable: bool | None = None,
    executor_kind: ExecKind | None = None,
    client_tag_id: uuid.UUID | None = None,
    project_tag_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    agent_mode: AgentMode = AgentMode.elapsed,
) -> list[TaskTimeReportRow]:
    """Per-task aggregate over completed entries (running timers
    excluded, no duration yet). Honours the same filter knobs as
    ``report`` (window, billable, executor kind, client/project tag) so
    the "By task" table and the charts above it answer the same question.
    Ordered by total_seconds desc (ties: task title).

    ``user_id`` scopes to one user's entries and defaults to None
    (org-wide), mirroring ``GET /time/entries``. It used to be hardwired
    to ``actor_id``: this panel was then the ONLY one on the page scoped
    to the caller while its siblings ``report`` and ``list_entries`` are
    org-scoped, so in a workspace with more than one member the table
    silently contradicted the report drawn right above it (same period,
    smaller totals, no visible reason). Scoping is now the caller's
    explicit choice, not a hidden asymmetry. For anyone but an owner the
    scope is the caller's own entries, and naming somebody else is refused
    (``services.economics``)."""
    user_id = await economics.time_owner_filter(
        session, org_id=org_id, actor_id=actor_id, user_id=user_id
    )
    entries = await _report_entries(
        session,
        org_id=org_id,
        start_from=start_from,
        start_to=start_to,
        billable=billable,
        executor_kind=executor_kind,
        client_tag_id=client_tag_id,
        project_tag_id=project_tag_id,
        user_id=user_id,
    )
    ctxs = await resolve_task_contexts(session, [e.task_id for e in entries])
    seconds_for = await _seconds_resolver(session, entries, agent_mode)
    # task_id -> [total, billable, count]
    acc: dict[uuid.UUID, list[int]] = {}
    for e in entries:
        slot = acc.setdefault(e.task_id, [0, 0, 0])
        secs = seconds_for(e)
        slot[0] += secs
        if e.billable:
            slot[1] += secs
        slot[2] += 1
    rows: list[TaskTimeReportRow] = []
    for task_id, (total, billable_s, count) in acc.items():
        ctx = ctxs.get(task_id, _EMPTY_CONTEXT)
        rows.append(
            TaskTimeReportRow(
                task_id=task_id,
                task_title=ctx.task_title,
                project_tag_id=ctx.project_tag_id,
                project_name=ctx.project_name,
                client_tag_id=ctx.client_tag_id,
                client_name=ctx.client_name,
                client_timezone=ctx.client_timezone,
                total_seconds=total,
                billable_seconds=billable_s,
                entry_count=count,
            )
        )
    rows.sort(key=lambda r: (-r.total_seconds, r.task_title or ""))
    return rows
