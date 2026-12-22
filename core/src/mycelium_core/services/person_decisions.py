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

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import DomainError, ForbiddenError, NotFoundError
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
    #: Read about one task (:func:`about_task`): whether the decision was
    #: taken in the round that task is in now, the one condition of a close
    #: on it (:func:`check_for_close`) that depends on the task rather than
    #: on the decision. None where no single task was asked about.
    of_current_round: bool | None = None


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
    found = {
        tid: rnd
        for tid, rnd in (
            await session.execute(
                select(Task.id, Task.work_round).where(
                    Task.id.in_(wanted), Task.org_id == org_id, Task.deleted_at.is_(None)
                )
            )
        ).tuples()
    }
    if len(found) != len(wanted):
        raise _invalid("task_not_found")
    me = await workers_svc.caller_identity(
        session, org_id=org_id, actor_id=actor_id, token_id=caller.token_id
    )
    row = PersonDecision(org_id=org_id, decided_by_identity_id=me, kind=kind.value, reason=text)
    session.add(row)
    await session.flush()
    # The round each task was in when read above: the database refuses the
    # link if the task has left it since (``task.decision_round_changed``),
    # rather than recording a round the person did not decide on.
    session.add_all(
        PersonDecisionTask(org_id=org_id, decision_id=row.id, task_id=t, work_round=found[t])
        for t in wanted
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


@dataclass(frozen=True, slots=True)
class Close:
    """One task to close citing the decision: the version the person saw
    and the state they chose, a state of that task's own workflow."""

    task_id: uuid.UUID
    expected_version: int
    state_id: uuid.UUID


async def decide_and_close(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    kind: DecisionKind,
    closes: Sequence[Close],
    reason: str,
) -> tuple[Decision, list[tuple[uuid.UUID, int]]]:
    """A person's decision about these tasks and the move of each into the
    state that closes it citing the decision, as one act (task 774fed68).

    The person asked for both or neither: a decision recorded under a close
    the server then refused is a decision the person did not take on its
    own, and an agent could later close the task citing it. So the decision
    is written and every move is made in the caller's transaction, and the
    first refused move raises out of it, which rolls the decision back with
    the moves made before it. The refusal names the task it is about
    (``task_id``) when the act was about more than one.

    Each move is the ordinary one (``tasks.set_state``) with the decision as
    its evidence: the workflow, the hold of another worker, the version the
    person saw and the evidence the state asks for are checked as for any
    other move. Returns the decision and each task's new version."""
    from mycelium_core.services import tasks as tasks_svc

    wanted = [c.task_id for c in closes]
    if len(set(wanted)) != len(wanted):
        raise _invalid("task_repeated")
    decision = await decide(
        session, org_id=org_id, actor_id=actor_id, kind=kind, task_ids=wanted, reason=reason
    )
    moved: list[tuple[uuid.UUID, int]] = []
    for c in closes:
        try:
            version = await tasks_svc.set_state(
                session,
                org_id=org_id,
                actor_id=actor_id,
                task_id=c.task_id,
                expected_version=c.expected_version,
                state_id=c.state_id,
                decision_id=decision.row.id,
            )
        except DomainError as exc:
            if len(closes) == 1:
                raise
            raise type(exc)(exc.code, **exc.params, task_id=str(c.task_id)) from exc
        moved.append((c.task_id, version))
    return decision, moved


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
    """The decisions that list the task, newest first, each saying whether
    it was taken in the round the task is in now: a decision of an earlier
    round closes nothing, and a person offered it in the interface would be
    offered a close the server refuses (task 774fed68)."""
    await require_role(session, org_id, actor_id, Role.member)
    rows = (
        await session.execute(
            select(PersonDecision, PersonDecisionTask.work_round == Task.work_round)
            .join(PersonDecisionTask, PersonDecisionTask.decision_id == PersonDecision.id)
            .join(Task, Task.id == PersonDecisionTask.task_id)
            .where(PersonDecisionTask.task_id == task_id, PersonDecision.org_id == org_id)
            .order_by(PersonDecision.created_at.desc(), PersonDecision.id)
        )
    ).all()
    return [
        Decision(row=r, task_ids=await _tasks_of(session, r.id), of_current_round=bool(current))
        for r, current in rows
    ]


async def get(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, decision_id: uuid.UUID
) -> PersonDecision:
    """One decision, read as :func:`about_task` reads them: by a member of
    the workspace. Its reason is never rewritten after it is recorded."""
    await require_role(session, org_id, actor_id, Role.member)
    row = (
        await session.execute(
            select(PersonDecision).where(
                PersonDecision.id == decision_id, PersonDecision.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(MessageCode.DECISION_NOT_FOUND)
    return row


async def revoke(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, decision_id: uuid.UUID
) -> Decision:
    """A person withdraws a decision: from now on it closes nothing. Once,
    and never undone; refused to anyone but a person acting with their own
    credential, as the decision itself is."""
    await require_role(session, org_id, actor_id, Role.member)
    caller = await caller_svc.current(session)
    if not caller.is_person:
        raise ForbiddenError(MessageCode.PERSON_DECISION_PERSON_ONLY)
    row = (
        await session.execute(
            select(PersonDecision)
            .where(PersonDecision.id == decision_id, PersonDecision.org_id == org_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise _invalid("decision_not_found")
    if row.revoked_at is not None:
        raise _invalid("already_revoked")
    # The database dates it and names the person whose session writes it
    # (trigger person_decisions_revoked_by_a_person).
    row.revoked_at = func.now()
    await session.flush()
    await session.refresh(row)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="person_decision",
        entity_id=row.id,
        action="revoke",
    )
    return Decision(row=row, task_ids=await _tasks_of(session, row.id))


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
    workspace, of the kind the close asks, written by a person, not
    revoked, and lists this task in the round the task is in now: a decision
    taken before a reopen is about work the reopen set aside (ninth
    verification of task b871a510)."""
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
    if dec.revoked_at is not None:
        raise refuse("decision_revoked")
    listed = (
        await session.execute(
            select(PersonDecisionTask.work_round, Task.work_round)
            .join(Task, Task.id == PersonDecisionTask.task_id)
            .where(
                PersonDecisionTask.decision_id == decision_id,
                PersonDecisionTask.task_id == task_id,
            )
        )
    ).one_or_none()
    if listed is None:
        raise refuse("decision_not_about_the_task")
    decided_in, now_in = listed
    if decided_in != now_in:
        raise refuse("decision_of_another_round")
    return dec
