"""Recurrence engine for tasks (migration 0094 ``tasks.recurrence``).

When a task with a ``recurrence`` spec transitions into a terminal
workflow state (typically ``done``), this module spawns the next
occurrence: a fresh task row in the initial workflow state with the
window (``start_at`` for appointments, ``due_date`` for reminders)
shifted forward by the spec, and the rest of the row cloned
(title, priority, assignee, owner, tags, billable, duration, etc.).

Spec format (jsonb on ``tasks.recurrence``):

::

    {
      "kind": "daily" | "weekly" | "monthly" | "yearly",
      "interval": <int, default 1>,
      "by_weekday": ["mon","tue","wed","thu","fri","sat","sun"],
        # weekly only; if omitted, repeats on the anchor's own weekday
      "by_month_day": <1..31>,
        # monthly only; if omitted, repeats on the anchor's own day
      "until": "YYYY-MM-DD"
        # optional end: if the next occurrence would fall after this
        # date, no spawn happens (the chain ends)
    }

Out of scope (RFC 5545 territory): per-occurrence exceptions
(EXDATE), composite RRULE (multiple BYxxx for a single rule),
positional weekdays (the "third Tuesday of the month" form). If a
caller needs them, extend this module rather than free-form the
jsonb -- the recurrence column has no schema enforcement so all
discipline lives here.
"""

from __future__ import annotations

import calendar
import datetime as dt
import uuid
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.identity import Identity
from mycelium_core.models.membership import Membership
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.task import Task
from mycelium_core.models.task_collaborator import TaskCollaborator
from mycelium_core.models.task_participant import TaskParticipant
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.models.user import User
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import identities as identities_svc
from mycelium_core.services import note_derivation, outbound_events, tag_assignment
from mycelium_core.services import workflow as wf_svc

_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _validate_spec(spec: dict[str, Any]) -> tuple[str, int]:
    kind = spec.get("kind")
    if kind not in ("daily", "weekly", "monthly", "yearly"):
        raise DomainError(MessageCode.DOMAIN_ERROR)
    interval = int(spec.get("interval", 1))
    if interval < 1:
        raise DomainError(MessageCode.DOMAIN_ERROR)
    if "by_weekday" in spec:
        days = spec["by_weekday"]
        if not isinstance(days, list) or not all(d in _WEEKDAYS for d in days):
            raise DomainError(MessageCode.DOMAIN_ERROR)
    if "by_month_day" in spec:
        dom = spec["by_month_day"]
        if not isinstance(dom, int) or not (1 <= dom <= 31):
            raise DomainError(MessageCode.DOMAIN_ERROR)
    if "until" in spec:
        try:
            dt.date.fromisoformat(spec["until"])
        except (TypeError, ValueError) as exc:
            raise DomainError(MessageCode.DOMAIN_ERROR) from exc
    return kind, interval


def _shift_monthly(anchor: dt.date, months: int, day: int | None = None) -> dt.date:
    """Anchor + N calendar months. If the resulting month does not have
    enough days for ``day`` (or the anchor's day when ``day`` is None),
    clamp to the last day of that month (Feb 31 -> Feb 28/29). Standard
    handling, matches Python ``relativedelta`` and most calendar apps."""
    target_year = anchor.year + (anchor.month - 1 + months) // 12
    target_month = (anchor.month - 1 + months) % 12 + 1
    target_day = day if day is not None else anchor.day
    last_day = calendar.monthrange(target_year, target_month)[1]
    return dt.date(target_year, target_month, min(target_day, last_day))


def next_occurrence_date(anchor: dt.date, spec: dict[str, Any]) -> dt.date | None:
    """Return the next occurrence strictly after ``anchor`` per the
    spec, or None if the chain ends (past ``until``). ``anchor`` is the
    date of the just-completed occurrence."""
    kind, interval = _validate_spec(spec)
    if kind == "daily":
        nxt = anchor + dt.timedelta(days=interval)
    elif kind == "weekly":
        nxt = _next_weekly(anchor, interval, spec.get("by_weekday"))
    elif kind == "monthly":
        nxt = _shift_monthly(anchor, interval, spec.get("by_month_day"))
    else:  # yearly
        try:
            nxt = anchor.replace(year=anchor.year + interval)
        except ValueError:
            # Feb 29 on a non-leap target year: clamp to Feb 28.
            nxt = anchor.replace(year=anchor.year + interval, day=28)
    until = spec.get("until")
    if until and nxt > dt.date.fromisoformat(until):
        return None
    return nxt


def _next_weekly(anchor: dt.date, interval: int, by_weekday: list[str] | None) -> dt.date:
    """Weekly recurrence: if ``by_weekday`` is set, find the next listed
    weekday after the anchor inside the current week; only when none of
    the listed days remain do we jump forward ``interval`` weeks and
    pick the earliest listed day. If ``by_weekday`` is empty / missing,
    simply add ``interval`` weeks."""
    if not by_weekday:
        return anchor + dt.timedelta(weeks=interval)
    target_indices = sorted({_WEEKDAYS.index(d) for d in by_weekday})
    anchor_idx = anchor.weekday()  # Monday=0..Sunday=6
    # Same-week candidates strictly AFTER anchor's weekday.
    later_this_week = [i for i in target_indices if i > anchor_idx]
    if later_this_week:
        return anchor + dt.timedelta(days=later_this_week[0] - anchor_idx)
    # Wrap to the next valid week (anchor's week + interval weeks).
    next_week_monday = anchor + dt.timedelta(days=(7 - anchor_idx) + (interval - 1) * 7)
    return next_week_monday + dt.timedelta(days=target_indices[0])


def next_occurrence_datetime(anchor: dt.datetime, spec: dict[str, Any]) -> dt.datetime | None:
    """Datetime variant for appointment-tasks. Preserves the anchor's
    time-of-day and tzinfo; shifts the date part per the spec."""
    nd = next_occurrence_date(anchor.date(), spec)
    if nd is None:
        return None
    return dt.datetime.combine(nd, anchor.timetz())


async def spawn_tag_ids(session: AsyncSession, *, template_task_id: uuid.UUID) -> list[uuid.UUID]:
    """The tag bag an occurrence spawned off ``template_task_id`` must
    be created with: the template's project plus its free-form facets,
    never its client.

    The client is DERIVED from the project by the choke-point
    (services/tag_assignment, docs/adr/0003), so copying the template's
    client tag would only give the resolver a chance to contradict
    itself. A template that drifted before the invariant landed (two
    projects, or a client belonging to another project) is normalised
    here, oldest project wins, rather than rejected: a spawn runs
    unattended (worker drain, completion hook) and must produce a clean
    occurrence, not fail once per occurrence on dirty template data.

    Shared by both spawn paths -- the ``tasks.recurrence`` jsonb hook
    below and the ``task_recurrences`` drain in services/notifications.
    """
    rows = (
        await session.execute(
            select(Tag.id, Tag.kind)
            .join(TaskTag, TaskTag.tag_id == Tag.id)
            .where(TaskTag.task_id == template_task_id)
            .order_by(Tag.created_at, Tag.id)
        )
    ).all()
    tag_ids = [tag_id for tag_id, kind in rows if kind in (TagKind.generic, TagKind.memory_channel)]
    project = next((tag_id for tag_id, kind in rows if kind is TagKind.project), None)
    if project is not None:
        tag_ids.insert(0, project)
    return tag_ids


async def maybe_spawn_next(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task: Task,
) -> Task | None:
    """Hook: invoked after a task transitions INTO a terminal state.
    No-op if the task has no recurrence. Spawns a sibling row with the
    window shifted forward by the spec and the rest cloned (title,
    priority, assignee, owner, tags, executor_kind, billable,
    duration). Participants are mirrored explicitly so an extra
    invitee carries over; the assignee mirror is handled by the
    0096 trigger on the insert.

    Returns the new ``Task`` or None if the chain ended (past
    ``until``)."""
    if not task.recurrence:
        return None
    spec: dict[str, Any] = task.recurrence
    new_start_at: dt.datetime | None = None
    new_due_date: dt.datetime | None = None
    if task.start_at is not None:
        new_start_at = next_occurrence_datetime(task.start_at, spec)
        if new_start_at is None:
            return None
    elif task.due_date is not None:
        # Migration 0005: due_date carries a time-of-day. Use the
        # datetime variant so we preserve hour/minute on the spawned
        # row (a 18:00 deadline stays 18:00 next occurrence).
        new_due_date = next_occurrence_datetime(task.due_date, spec)
        if new_due_date is None:
            return None
    else:
        # Neither anchor present: nothing to shift. A plain recurring
        # task without a date is a config bug; do not spawn silently.
        return None

    # Reset to the initial state of the same workflow as the
    # just-completed task; otherwise the spawn would inherit "done".
    workflow = await wf_svc.effective_workflow_for_task(session, org_id, task.id)
    initial = (
        await session.execute(
            select(WorkflowState).where(
                WorkflowState.workflow_id == workflow.id,
                WorkflowState.is_initial.is_(True),
            )
        )
    ).scalar_one()

    # The spawn is a NEW assignment, not preserved history: cloning the
    # assignee of a template whose principal has since been deactivated
    # would mint fresh, un-actionable tasks for them forever, past the
    # resolver that refuses exactly that on every other write path. An
    # inactive assignee spawns UNASSIGNED, where the task is at least
    # visible in the unassigned queue instead of parked on a dead handle.
    carry_assignee = task.assignee_id is not None and await identities_svc.identity_is_bindable(
        session, org_id=org_id, identity_id=task.assignee_id
    )

    new_task = Task(
        org_id=org_id,
        title=task.title,
        description=task.description,
        priority=task.priority,
        importance=task.importance,
        urgency=task.urgency,
        start_date=task.start_date,
        due_date=new_due_date if new_start_at is None else task.due_date,
        billable=task.billable,
        state_id=initial.id,
        parent_task_id=task.parent_task_id,
        owner_id=task.owner_id,
        assignee_id=task.assignee_id if carry_assignee else None,
        executor_kind=task.executor_kind,
        estimate_effort_h=task.estimate_effort_h,
        required_capabilities=list(task.required_capabilities or []),
        monetary_cost=task.monetary_cost,
        location=task.location,
        necessity=task.necessity,
        budget_id=task.budget_id,
        created_by_identity_id=task.created_by_identity_id,
        created_by_token_id=task.created_by_token_id,
        start_at=new_start_at,
        duration_minutes=task.duration_minutes if new_start_at is not None else None,
        recurrence=spec,
    )
    session.add(new_task)
    await session.flush()
    # The text is the template's: so is what it was written from.
    await note_derivation.copy_task_record(session, from_task_id=task.id, to_task_id=new_task.id)

    # Tags: the spawn keeps the template's focus/filter context, but it
    # is a NEW entity, so its client/project pair goes through the
    # choke-point like any other write (docs/adr/0003) instead of being
    # cloned row by row out of task_tags. ``spawn_tag_ids`` hands over
    # an already-normalised bag, so a template that drifted cannot make
    # this raise inside the completion path.
    structural = await tag_assignment.resolve_structural(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        requested=await spawn_tag_ids(session, template_task_id=task.id),
    )
    await tag_assignment.set_structural(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=new_task.id,
        structural=structural,
        on_create=True,
    )
    for tag_id in structural.generic_ids:
        await tag_assignment.attach_generic(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="task",
            entity_id=new_task.id,
            tag_id=tag_id,
            on_create=True,
        )

    # Copy task_collaborators (the M:N "extra hands" set; the singular
    # assignee is on tasks.assignee_id and already copied above).
    # Live members only, for the same reason the assignee is dropped
    # above: these are NEW rows on a NEW task. Cloning a collaborator who
    # was deactivated or removed would write work at one door that the
    # reminder scan then silently discards at another.
    collab_rows = (
        (
            await session.execute(
                select(TaskCollaborator.user_id)
                .join(User, User.id == TaskCollaborator.user_id)
                .join(
                    Membership,
                    and_(
                        Membership.user_id == TaskCollaborator.user_id,
                        Membership.org_id == org_id,
                    ),
                )
                .where(TaskCollaborator.task_id == task.id, User.is_active.is_(True))
            )
        )
        .scalars()
        .all()
    )
    for uid in collab_rows:
        session.add(TaskCollaborator(org_id=org_id, task_id=new_task.id, user_id=uid))

    # Copy EXTRA participants only (not the assignee mirror -- the 0096
    # trigger already inserted that one on the new_task insert above).
    if new_start_at is not None:
        extras = (
            (
                await session.execute(
                    select(TaskParticipant.identity_id)
                    .join(Identity, Identity.id == TaskParticipant.identity_id)
                    .where(
                        TaskParticipant.task_id == task.id,
                        TaskParticipant.identity_id != task.assignee_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        for ident_id in extras:
            session.add(
                TaskParticipant(
                    org_id=org_id,
                    task_id=new_task.id,
                    identity_id=ident_id,
                    start_at=new_start_at,
                    duration_minutes=task.duration_minutes,
                )
            )

    await session.flush()
    # No audit row for the spawn itself: the source ``set_state`` audit
    # captures the intent, and the tag writes above are already
    # attributed to ``actor_id`` by the choke-point.
    # Workspace webhooks (ADR-0090): the next occurrence is a new task in the
    # list, announced like any other, after its tags. Never fails the spawn.
    await outbound_events.task_created(session, org_id=org_id, task_id=new_task.id)
    return new_task
