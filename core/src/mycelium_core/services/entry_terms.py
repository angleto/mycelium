"""What a time entry is worth and how long it counts, for the code that writes
it and for whoever says beforehand what a correction will make of it.

A module of its own, below both, as ``link_ends`` is and for the same
reason: ``time_tracking`` imports the task services, which import the
decision requests, whose sentence a person confirms is made here. Written
apart from this code that sentence said of an entry moved to another task
"at its rate", and the entry went from 100 to 40 an hour (verification of
8028822e, 2026-12-21).
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import DomainError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.client_profile import ClientProfile
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.task import Task
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.models.time_entry import TimeEntry


async def structural_keys(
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


async def rate_of(
    session: AsyncSession, task_id: uuid.UUID, *, agent: bool = False, hold: bool = False
) -> tuple[Decimal | None, str, bool]:
    """Rate + currency (from the task's project) + the billable default
    (from that project's CLIENT — billing is a client relationship).
    Defaults (no project / no client): no rate, EUR, billable. An agent's
    entry takes the client's agent rate, or its hourly rate when there is
    none (docs/adr/0083).

    ``hold``: nobody changes the client's terms until this transaction ends,
    so what a person confirmed is what the act then reads. It does not hold
    which client the task's project has."""
    project = (await structural_keys(session, [task_id], TagKind.project)).get(task_id)
    if project is None:
        return (None, "EUR", True)
    project_tag_id = project[0]
    prof = (
        await session.execute(select(ProjectProfile).where(ProjectProfile.tag_id == project_tag_id))
    ).scalar_one_or_none()
    if prof is None or prof.client_tag_id is None:
        return (None, "EUR", True)
    # Rate, currency AND billable default all live on the client.
    of_client = select(ClientProfile).where(ClientProfile.tag_id == prof.client_tag_id)
    if hold:
        of_client = of_client.with_for_update(read=True)
    cp = (await session.execute(of_client)).scalar_one_or_none()
    if cp is None:
        return (None, "EUR", True)
    rate = cp.agent_hourly_rate if agent and cp.agent_hourly_rate is not None else cp.hourly_rate
    return (rate, cp.currency, cp.default_billable)


def effective_billable(explicit: bool | None, task: Task, client_default: bool) -> bool:
    """Explicit arg wins; else the task override; else the client's
    default_billable (true with no client)."""
    if explicit is not None:
        return explicit
    if task.billable is not None:
        return task.billable
    return client_default


def counted(
    *,
    duration_seconds: int | None,
    accumulated_seconds: int,
    resumed_at: dt.datetime | None,
    at: dt.datetime,
) -> int:
    """The seconds an entry counts at ``at``: a closed entry its duration, an
    open one what its segments banked plus the one running, if any (none
    while it is paused). What stopping it at ``at`` bills, and what a
    correction is compared with: compared with the duration alone, a paused
    timer closed at an end said nothing and went from one hour billed to
    four (verification of 79a2cea3, 2026-12-21)."""
    if duration_seconds is not None:
        return duration_seconds
    running = 0 if resumed_at is None else int((at - resumed_at).total_seconds())
    return accumulated_seconds + running


def check_interval(started_at: dt.datetime, ended_at: dt.datetime | None) -> None:
    if ended_at is not None and ended_at <= started_at:
        raise DomainError(MessageCode.TIME_ENTRY_INVALID)


async def corrected(
    session: AsyncSession, entry: TimeEntry, change: Mapping[str, Any], *, hold: bool = False
) -> dict[str, Any]:
    """The columns a correction writes besides the ones it names: the rate,
    the currency and whether it is billed, and the interval with the time it
    counts. ``change`` holds the arguments given, a null among them being a
    value; an empty answer means that neither money nor time is touched.
    ``hold``: see :func:`rate_of`."""
    out: dict[str, Any] = {}
    if "started_at" in change or "ended_at" in change:
        started = change.get("started_at", entry.started_at)
        # ended_at explicitly in the change wins (including an explicit
        # None to "un-stop"); otherwise the stored value is kept.
        ended = change["ended_at"] if "ended_at" in change else entry.ended_at
        check_interval(started, ended)
        seconds = None if ended is None else int((ended - started).total_seconds())
        # A manual interval correction collapses the entry to one
        # contiguous segment: the explicit [start, end] overrides any
        # prior pause banking. Un-stopping (ended None) reopens a live
        # segment running from the start; finalizing banks the whole
        # interval (accumulated == duration).
        out |= {
            "started_at": started,
            "ended_at": ended,
            "duration_seconds": seconds,
            "accumulated_seconds": seconds or 0,
            "resumed_at": started if ended is None else None,
        }

    # Re-snapshot billing when the entry moves to a different task OR
    # when ``billable`` is explicitly toggled. Moving an entry to a task
    # under a different client must follow the chain (a Kiwi entry
    # reassigned to a non-billable internal task is now non-billable
    # and earns 0 EUR; the reverse mistake also self-corrects). The
    # snapshot is overwritten: this is a correction, not history.
    if "task_id" in change or "billable" in change:
        task_id = change.get("task_id", entry.task_id)
        task = await session.get(Task, task_id)
        if task is None:
            raise NotFoundError(MessageCode.TASK_NOT_FOUND)
        rate, currency, client_billable = await rate_of(
            session, task.id, agent=entry.worker_id is not None, hold=hold
        )
        # When the user explicitly toggles billable in this change, that
        # value is the override; otherwise let effective_billable walk
        # the chain (task.billable -> client.default_billable). Passing
        # the stored ``entry.billable`` as the explicit would pin the
        # final value and defeat the whole point of re-snapshotting.
        out |= {
            "rate_snapshot": rate,
            "currency": currency,
            "billable": effective_billable(change.get("billable"), task, client_billable),
        }
    return out
