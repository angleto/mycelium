"""A dependency as its reader meets it: a wait, with its why and its who
(task fe7fa7e7, docs/adr/0129).

``readiness`` decides whether a dependency holds a task back; this module
says it. One statement reads, for each dependency, both tasks by title and
state, why the one waits for the other, who set it and when, whether it
holds the waiting task now, and how many others hold it too, so that a
surface can say "A cannot start: it waits for B to finish" and "A will be
able to start" without asking again or deciding anything itself. A task, a
lease, the Connections panel, the dependency list and the graph all read it
here.

**Who set it** is the ``create`` entry of the activity log under the
dependency's id, which the database stamps with the kind of caller. There
is no author column: one added now would be empty for every dependency that
exists, while the log names their author too. A dependency put back keeps
its id, hence its author (``dependencies.restore_dependency``).

**Who put it back** is the latest ``restore`` entry under the same id. It is
said beside who set it and never in its place: the reason and the date are
the setter's, and the wait being there now is the other's act. Without it a
wait a person had ended and an agent put back read as the person's.

**Holding** is stricter than ``readiness.holds_back``: a wait holds a task
only while that task awaits its start, and not from the bin. A finish
constraint (FF, SF) never holds a start.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import ColumnElement, and_, cast, func, or_, select, true
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from mycelium_core.i18n import MessageCode, render
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.agent_token import AgentToken
from mycelium_core.models.dependency import DependencyType, TaskDependency
from mycelium_core.models.identity import Identity
from mycelium_core.models.task import Task
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import readiness


class PutBack(BaseModel):
    """Who last put back a wait that had been ended."""

    by: str | None = Field(description="Their handle; null when not known.")
    by_agent: bool = Field(description="Whether an agent put it back, and not a person.")
    at: dt.datetime


class Why(BaseModel):
    """Why one task waits for another, and who said so."""

    type: DependencyType = Field(
        description="FS: until the other finishes. SS: until it starts. FF and SF bind the "
        "planned dates and hold no start."
    )
    reason: str | None = Field(
        description="Why it waits, as whoever set it wrote; null: set before reasons were recorded."
    )
    set_by: str | None = Field(description="The handle of who set it; null when not known.")
    set_by_agent: bool = Field(description="Whether an agent set it, and not a person.")
    set_at: dt.datetime
    put_back: PutBack | None = Field(
        None, description="Who put it back, when it was ended and put back; null: never ended."
    )


class Hold(Why):
    """What keeps a task from starting now: one wait, named by the task it
    waits for. ``dependency_id`` is what ending it takes."""

    dependency_id: uuid.UUID
    task_id: uuid.UUID = Field(description="The task waited for.")
    title: str
    state: str = Field(description="The state that task is in.")


class Wait(Why):
    """One dependency with both its ends: the successor waits for the
    predecessor."""

    id: uuid.UUID
    predecessor_id: uuid.UUID
    predecessor_title: str
    predecessor_state: str
    successor_id: uuid.UUID
    successor_title: str
    successor_state: str
    lag_working_minutes: int
    version: int
    holding: bool = Field(
        description="Whether the successor cannot start now because of this dependency."
    )
    other_holds: int = Field(
        description="How many other dependencies hold the successor now: with 0, ending this "
        "one lets it start."
    )


def _holding(succ: Any, succ_state: Any, pred: Any, pred_state: Any, dep: Any) -> Any:
    return and_(
        succ_state.awaits_start.is_(True),
        succ.deleted_at.is_(None),
        pred.deleted_at.is_(None),
        readiness.holds_back(dep, pred, pred_state),
    )


@dataclass(frozen=True)
class _Act:
    """One entry of the activity log, as far as it says who."""

    actor: uuid.UUID | None
    kind: str
    subject: uuid.UUID | None
    at: dt.datetime


async def _who(
    session: AsyncSession, *, org_id: uuid.UUID, acts: Sequence[_Act]
) -> dict[_Act, tuple[str | None, bool]]:
    """The handle behind each act, and whether an agent's: the assistant's
    when its token is bound to one, else the one of the user the credential
    acts for."""
    callers = {a: caller_svc.classify(a.kind, a.subject) for a in acts}
    tokens = {c.token_id for c in callers.values() if c.token_id is not None}
    users = {a.actor for a in acts if a.actor is not None}
    by_token: dict[uuid.UUID, str] = {}
    if tokens:
        for tid, handle in (
            await session.execute(
                select(AgentToken.id, Identity.handle)
                .join(Identity, Identity.ai_assistant_id == AgentToken.assistant_id)
                .where(AgentToken.id.in_(tokens), Identity.org_id == org_id)
            )
        ).all():
            by_token[tid] = handle
    by_user: dict[uuid.UUID, str] = {}
    if users:
        for uid, handle in (
            await session.execute(
                select(Identity.user_id, Identity.handle).where(
                    Identity.user_id.in_(users), Identity.org_id == org_id
                )
            )
        ).all():
            by_user[uid] = handle
    out: dict[_Act, tuple[str | None, bool]] = {}
    for a, c in callers.items():
        handle = by_token.get(c.token_id) if c.token_id is not None else None
        out[a] = (
            handle or (by_user.get(a.actor) if a.actor is not None else None),
            c.is_model,
        )
    return out


def _logged(org_id: uuid.UUID, action: str, *, latest: bool) -> Any:
    """The first or the latest entry of ``action`` under each dependency."""
    return (
        select(
            ActivityLog.actor_id.label("actor"),
            ActivityLog.actor_kind.label("kind"),
            ActivityLog.actor_subject_id.label("subject"),
            ActivityLog.ts.label("at"),
        )
        .where(
            ActivityLog.org_id == org_id,
            ActivityLog.entity == "dependency",
            ActivityLog.entity_id == TaskDependency.id,
            ActivityLog.action == action,
        )
        .order_by(ActivityLog.ts.desc() if latest else ActivityLog.ts)
        .limit(1)
        .lateral()
    )


async def read(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    where: ColumnElement[bool] | None = None,
    holding_only: bool = False,
    live_only: bool = False,
    limit: int | None = None,
    after: tuple[dt.datetime, uuid.UUID] | None = None,
) -> list[Wait]:
    """The dependencies ``where`` selects (a condition on
    ``TaskDependency``), newest first in a total order, with ``limit`` and
    the ``after`` cursor paging it. ``live_only`` leaves out the ones with an
    end in the bin."""
    pred, succ = aliased(Task), aliased(Task)
    pred_state, succ_state = aliased(WorkflowState), aliased(WorkflowState)
    holding = _holding(succ, succ_state, pred, pred_state, TaskDependency)
    # The other dependencies of the same successor that hold it: the
    # successor's own side is read again because the count is null without
    # its row, not because it differs.
    d2, p2, ps2 = aliased(TaskDependency), aliased(Task), aliased(WorkflowState)
    others = (
        select(func.count())
        .select_from(d2)
        .join(p2, p2.id == d2.predecessor_id)
        .join(ps2, ps2.id == p2.state_id)
        .where(
            d2.successor_id == TaskDependency.successor_id,
            d2.id != TaskDependency.id,
            _holding(succ, succ_state, p2, ps2, d2),
        )
        .correlate(TaskDependency, succ, succ_state)
        .scalar_subquery()
    )
    made = _logged(org_id, "create", latest=False)
    back = _logged(org_id, "restore", latest=True)
    stmt = (
        select(
            TaskDependency,
            pred.title.label("pred_title"),
            pred_state.name.label("pred_state"),
            succ.title.label("succ_title"),
            succ_state.name.label("succ_state"),
            holding.label("holding"),
            others.label("others"),
            made.c.actor.label("made_actor"),
            made.c.kind.label("made_kind"),
            made.c.subject.label("made_subject"),
            made.c.at.label("made_at"),
            back.c.actor.label("back_actor"),
            back.c.kind.label("back_kind"),
            back.c.subject.label("back_subject"),
            back.c.at.label("back_at"),
        )
        .join(pred, pred.id == TaskDependency.predecessor_id)
        .join(pred_state, pred_state.id == pred.state_id)
        .join(succ, succ.id == TaskDependency.successor_id)
        .join(succ_state, succ_state.id == succ.state_id)
        .outerjoin(made, true())
        .outerjoin(back, true())
        .where(TaskDependency.org_id == org_id)
        .order_by(TaskDependency.created_at.desc(), TaskDependency.id)
    )
    if where is not None:
        stmt = stmt.where(where)
    if holding_only:
        stmt = stmt.where(holding)
    if live_only:
        stmt = stmt.where(pred.deleted_at.is_(None), succ.deleted_at.is_(None))
    if after is not None:
        at, last = after
        stmt = stmt.where(
            or_(
                TaskDependency.created_at < at,
                and_(TaskDependency.created_at == at, TaskDependency.id > last),
            )
        )
    if limit is not None and limit > 0:
        stmt = stmt.limit(limit)
    rows = (await session.execute(stmt)).all()
    # No entry in the log: not known, and not said to be an agent.
    acts = [
        (
            _Act(r.made_actor, r.made_kind, r.made_subject, r.made_at) if r.made_kind else None,
            _Act(r.back_actor, r.back_kind, r.back_subject, r.back_at) if r.back_kind else None,
        )
        for r in rows
    ]
    who = await _who(session, org_id=org_id, acts=[a for pair in acts for a in pair if a])
    out = []
    for r, (set_, put) in zip(rows, acts, strict=True):
        d: TaskDependency = r.TaskDependency
        handle, by_agent = who[set_] if set_ else (None, False)
        put_by, put_by_agent = who[put] if put else (None, False)
        out.append(
            Wait(
                id=d.id,
                predecessor_id=d.predecessor_id,
                predecessor_title=r.pred_title,
                predecessor_state=r.pred_state,
                successor_id=d.successor_id,
                successor_title=r.succ_title,
                successor_state=r.succ_state,
                type=d.type,
                lag_working_minutes=d.lag_working_minutes,
                version=d.version,
                reason=d.reason,
                set_by=handle,
                set_by_agent=by_agent,
                set_at=d.created_at,
                put_back=PutBack(by=put_by, by_agent=put_by_agent, at=put.at) if put else None,
                holding=bool(r.holding),
                other_holds=int(r.others),
            )
        )
    return out


async def holds(
    session: AsyncSession, *, org_id: uuid.UUID, task_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[Hold]]:
    """For each of ``task_ids`` that a dependency keeps from starting now,
    what keeps it, oldest wait first; a task absent from the answer may be
    started, or has started. One read for any number of tasks, so a list
    pays once and not per row.

    This is what a read of a task tells its reader ahead of the
    ``task.held_back`` refusal of a start (docs/adr/0113): the same
    predicate, so the two cannot disagree. The successor's state is read in
    the same statement, so no caller answers from one it loaded earlier."""
    if not task_ids:
        return {}
    rows = await read(
        session,
        org_id=org_id,
        # The ids go as one array, unnested into a join. Measured on a list of
        # 1500 tasks with 400 waits, median of 15: 111 ms, against 199 ms with
        # one parameter per task and 1127 ms with ``= ANY(array)``, which the
        # planner scans again for each row.
        where=TaskDependency.successor_id.in_(
            select(func.unnest(cast(list(set(task_ids)), ARRAY(PG_UUID))))
        ),
        holding_only=True,
    )
    out: dict[uuid.UUID, list[Hold]] = {}
    for w in reversed(rows):
        out.setdefault(w.successor_id, []).append(
            Hold(
                dependency_id=w.id,
                task_id=w.predecessor_id,
                title=w.predecessor_title,
                state=w.predecessor_state,
                **w.model_dump(include=set(Why.model_fields)),
            )
        )
    return out


_SENTENCES = {
    DependencyType.FS: MessageCode.WAIT_FS,
    DependencyType.SS: MessageCode.WAIT_SS,
    DependencyType.FF: MessageCode.WAIT_FF,
    DependencyType.SF: MessageCode.WAIT_SF,
}


def sentence(wait: Wait, language: str) -> str:
    """The wait in words, the task that waits first: two waits for one task
    differ from the first words."""
    return render(
        _SENTENCES[wait.type],
        language,
        successor=wait.successor_title,
        predecessor=wait.predecessor_title,
    )
