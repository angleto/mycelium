"""A person's decision about a set of tasks, written as an act (task
b871a510, migration 0063, docs/adr/0102).

:func:`decide` is a person's: a model reaching it is refused here and by
the database (``person_decisions_by_a_person``). :func:`check_for_close` is
what a model closing a task as ``wontfix`` must pass: the decision it cites
is a person's, of this workspace, of that kind, and lists the task. Nothing
is read from any text: which tasks were decided is the list the person
submitted.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import DomainError, ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.identity import Identity, IdentityKind
from mycelium_core.models.membership import Role
from mycelium_core.models.person_decision import (
    REASON_MAX,
    DecisionKind,
    PersonDecision,
    PersonDecisionTask,
)
from mycelium_core.models.task import Task
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import audit
from mycelium_core.services import caller as caller_svc
from mycelium_core.services.rbac import require_role

#: Most tasks one decision lists.
TASKS_MAX = 200


@dataclass(frozen=True, slots=True)
class Decision:
    row: PersonDecision
    task_ids: list[uuid.UUID]


def _invalid(reason: str) -> DomainError:
    return DomainError(MessageCode.PERSON_DECISION_INVALID, reason=reason)


async def decide(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    kind: DecisionKind,
    task_ids: Sequence[uuid.UUID],
    reason: str,
) -> Decision:
    """Record the calling person's decision about these tasks, with the
    reason they give. Refused to anyone but a person acting with their own
    credential: no agent, no Telegram turn, not the system."""
    await require_role(session, org_id, actor_id, Role.member)
    caller = await caller_svc.current(session)
    if not caller.is_person:
        raise ForbiddenError(MessageCode.PERSON_DECISION_PERSON_ONLY)
    text = reason.strip()
    if not text:
        raise _invalid("reason_missing")
    if len(text) > REASON_MAX:
        raise _invalid("reason_too_long")
    wanted = list(dict.fromkeys(task_ids))
    if not wanted:
        raise _invalid("no_tasks")
    if len(wanted) > TASKS_MAX:
        raise _invalid("too_many_tasks")
    found = set(
        (
            await session.execute(
                select(Task.id).where(
                    Task.id.in_(wanted), Task.org_id == org_id, Task.deleted_at.is_(None)
                )
            )
        ).scalars()
    )
    if len(found) != len(wanted):
        raise _invalid("task_not_found")
    me = await workers_svc.caller_identity(
        session, org_id=org_id, actor_id=actor_id, token_id=caller.token_id
    )
    row = PersonDecision(org_id=org_id, decided_by_identity_id=me, kind=kind.value, reason=text)
    session.add(row)
    await session.flush()
    session.add_all(
        PersonDecisionTask(org_id=org_id, decision_id=row.id, task_id=t) for t in wanted
    )
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="person_decision",
        entity_id=row.id,
        action="decide",
        diff={"kind": kind.value, "task_ids": [str(t) for t in wanted]},
    )
    return Decision(row=row, task_ids=wanted)


async def _tasks_of(session: AsyncSession, decision_id: uuid.UUID) -> list[uuid.UUID]:
    return list(
        (
            await session.execute(
                select(PersonDecisionTask.task_id)
                .where(PersonDecisionTask.decision_id == decision_id)
                .order_by(PersonDecisionTask.task_id)
            )
        ).scalars()
    )


async def about_task(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, task_id: uuid.UUID
) -> list[Decision]:
    """The decisions that list the task, newest first."""
    await require_role(session, org_id, actor_id, Role.member)
    rows = (
        await session.execute(
            select(PersonDecision)
            .join(PersonDecisionTask, PersonDecisionTask.decision_id == PersonDecision.id)
            .where(PersonDecisionTask.task_id == task_id, PersonDecision.org_id == org_id)
            .order_by(PersonDecision.created_at.desc(), PersonDecision.id)
        )
    ).scalars()
    return [Decision(row=r, task_ids=await _tasks_of(session, r.id)) for r in rows]


async def check_for_close(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID,
    decision_id: uuid.UUID,
    kind: DecisionKind,
    refuse: Callable[[str], Exception],
) -> PersonDecision:
    """The decision a close cites, or the close refused: it is of this
    workspace, of the kind the close asks, written by a person, and lists
    this task."""
    dec = (
        await session.execute(
            select(PersonDecision).where(
                PersonDecision.id == decision_id, PersonDecision.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if dec is None:
        raise refuse("decision_not_found")
    if dec.kind != kind.value:
        raise refuse("decision_of_another_kind")
    decider = (
        await session.execute(
            select(Identity.kind).where(Identity.id == dec.decided_by_identity_id)
        )
    ).scalar_one_or_none()
    if decider != IdentityKind.user:
        raise refuse("decision_not_a_persons")
    listed = (
        await session.execute(
            select(PersonDecisionTask.task_id).where(
                PersonDecisionTask.decision_id == decision_id,
                PersonDecisionTask.task_id == task_id,
            )
        )
    ).scalar_one_or_none()
    if listed is None:
        raise refuse("decision_not_about_the_task")
    return dec
