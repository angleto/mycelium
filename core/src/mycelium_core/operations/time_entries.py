"""Time on the registry (ADR-0068): pausing and resuming a timer, and
correcting or deleting an entry.

Pausing and resuming are ordinary writes under ``time:write``, like starting
and stopping: a person pauses their own timer, and a model pauses the timer
of the worker it names, never the person's (docs/adr/0083). Correcting and
deleting an entry stay a person's act, an agent's own entries included: the
service refuses every other caller, and the declaration says the same.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Self

from pydantic import BaseModel, Field, field_validator, model_validator

from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.models.time_entry import TimeEntry
from mycelium_core.operations import Kind, NullMeans, OpCtx, Target, null, operation
from mycelium_core.services import time_tracking as svc
from mycelium_core.services.entry_terms import check_interval

TIME = "time"


class TimerIn(BaseModel):
    task_id: uuid.UUID | None = Field(
        None, description="The task's timer; omitted, the serial timer."
    )
    worker_id: uuid.UUID | None = Field(
        None,
        description=(
            "The worker an agent times as, required of every caller but a person "
            "and refused from a person: the agent acts on that worker's timer only."
        ),
    )


class TimeEntryOut(BaseModel):
    entry_id: uuid.UUID
    task_id: uuid.UUID | None
    started_at: dt.datetime
    ended_at: dt.datetime | None
    paused: bool = Field(description="Open and frozen: the elapsed does not tick.")
    version: int


def _entry(e: TimeEntry) -> TimeEntryOut:
    return TimeEntryOut(
        entry_id=e.id,
        task_id=e.task_id,
        started_at=e.started_at,
        ended_at=e.ended_at,
        paused=e.ended_at is None and e.resumed_at is None,
        version=e.version,
    )


@operation(
    "time.timer.pause",
    domain=TIME,
    kind=Kind.WRITE,
    access="time:write",
    params=TimerIn,
    result=TimeEntryOut,
)
async def pause_timer(ctx: OpCtx, p: TimerIn) -> TimeEntryOut:
    """Pause a running timer: the person's own, or an agent's worker's.

    A person's entry stays open with its elapsed banked and frozen. An agent
    passes its ``worker_id`` and pauses that worker's timer, never the
    person's: its entry ends as on stop, and resume_timer starts the next
    one. A no-op if already paused; refused if there is nothing to pause."""
    e = await svc.pause_timer(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        task_id=p.task_id,
        worker_id=p.worker_id,
    )
    return _entry(e)


@operation(
    "time.timer.resume",
    domain=TIME,
    kind=Kind.WRITE,
    access="time:write",
    params=TimerIn,
    result=TimeEntryOut,
)
async def resume_timer(ctx: OpCtx, p: TimerIn) -> TimeEntryOut:
    """Resume a paused timer: the person's own, or an agent's worker's.

    A person's entry ticks again from its banked total. An agent passes its
    ``worker_id``: a new entry starts from that worker's last paused one,
    with its task, note, billability and memo. A no-op if it is running;
    refused if there is nothing to resume."""
    e = await svc.resume_timer(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        task_id=p.task_id,
        worker_id=p.worker_id,
    )
    return _entry(e)


class EntryUpdateIn(BaseModel):
    entry_id: uuid.UUID
    expected_version: int = Field(description="The entry's version you read.")
    memo: str | None = Field(None, json_schema_extra=null(NullMeans.keeps))
    billable: bool | None = Field(None, json_schema_extra=null(NullMeans.keeps))
    task_id: uuid.UUID | None = Field(
        None,
        description="Reassign to this task (project and client follow).",
        json_schema_extra=null(NullMeans.keeps),
    )
    note_id: uuid.UUID | None = Field(
        None,
        description="Link this work note; it must share the entry's task.",
        json_schema_extra=null(NullMeans.keeps),
    )
    clear_note_id: bool = Field(False, description="Unlink the work note.")
    started_at: dt.datetime | None = Field(None, json_schema_extra=null(NullMeans.keeps))
    ended_at: dt.datetime | None = Field(
        None,
        description="Omitted, kept; given, set (duration recomputed).",
        json_schema_extra=null(NullMeans.keeps),
    )

    @field_validator("started_at", "ended_at")
    @classmethod
    def _zoned(cls, value: dt.datetime | None) -> dt.datetime | None:
        """A time with no zone is UTC, as the person is shown it; the driver
        would read it in the zone of the machine it runs on."""
        return value.replace(tzinfo=dt.UTC) if value is not None and value.tzinfo is None else value

    @model_validator(mode="after")
    def _agrees(self) -> Self:
        """Refuse arguments that contradict each other, so that nobody is
        asked to confirm both: with a note to link and the order to unlink,
        the entry was left with none and the person read "linked" and
        "unlinked" (task 5f5e8241)."""
        if self.clear_note_id and self.note_id is not None:
            raise DomainError(MessageCode.TIME_ENTRY_NOTE_CONTRADICTION)
        if self.started_at is not None:
            check_interval(self.started_at, self.ended_at)
        return self


class EntryVersionOut(BaseModel):
    entry_id: uuid.UUID
    version: int


@operation(
    "time.entry.update",
    domain=TIME,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=EntryUpdateIn,
    result=EntryVersionOut,
    targets=(
        Target("time_entries", "entry_id"),
        Target("tasks", "task_id"),
        Target("notes", "note_id"),
    ),
)
async def update_entry(ctx: OpCtx, p: EntryUpdateIn) -> EntryVersionOut:
    """Correct a time entry: its memo, billability, task, work note or
    interval. Only the fields given change. A person's act."""
    values: dict[str, Any] = {}
    for name in ("memo", "billable", "task_id", "started_at", "ended_at"):
        value = getattr(p, name)
        if value is not None:
            values[name] = value
    if p.clear_note_id:
        values["note_id"] = None
    elif p.note_id is not None:
        values["note_id"] = p.note_id
    version = await svc.update_entry(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        entry_id=p.entry_id,
        expected_version=p.expected_version,
        values=values,
    )
    return EntryVersionOut(entry_id=p.entry_id, version=version)


class EntryIn(BaseModel):
    entry_id: uuid.UUID


class EntryDeletedOut(BaseModel):
    entry_id: uuid.UUID
    deleted: bool


@operation(
    "time.entry.delete",
    domain=TIME,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=EntryIn,
    result=EntryDeletedOut,
    targets=(Target("time_entries", "entry_id"),),
)
async def delete_entry(ctx: OpCtx, p: EntryIn) -> EntryDeletedOut:
    """Delete a time entry, its interval and memo with it: what the reports
    count changes. A person's act."""
    await svc.delete_entry(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, entry_id=p.entry_id
    )
    return EntryDeletedOut(entry_id=p.entry_id, deleted=True)
