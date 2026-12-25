"""A person's decision about a set of tasks, written as an act (task
b871a510, migration 0063, docs/adr/0102).

:func:`decide` is a person's: a model reaching it is refused here and by
the database (``person_decisions_by_a_person``). :func:`check_for_close` is
what a model closing a task as ``wontfix`` must pass: the decision it cites
is a person's, of this workspace, of that kind, and lists the task. Nothing
is read from any text: which tasks were decided is the list the person
submitted.

A decision STANDS on a task while a person is on record for it, nobody
revoked it and the task is in the round it was taken in (:func:`stands`).
While one does, the task is not worked: a model does not take it for work
unless it cites the decision, which is taking it to bring it to its close
(:func:`assert_not_decided`), the queue and the dispatch loop pass over it
(:func:`decided`), and whoever reads the task or opens a question on it is
given the decision first, in the person's words (:func:`standing`). Until then
a decision was read only at the close: a task decided on 10 December 2026 and
left in ``todo`` was taken for work eight times and checked seven, and the
decision was told in none of the fifteen takes (task 76a015d2). A person is
not stopped: the decision is theirs.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import ColumnElement, Select, and_, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import ConflictError, DomainError, ForbiddenError, NotFoundError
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
from mycelium_core.services import identities as identities_svc
from mycelium_core.services.quoting import short
from mycelium_core.services.rbac import acting_role, require_role, role_at_least

#: Most tasks one decision lists.
TASKS_MAX = 200
#: How much of a standing decision's reason a read of the task carries, in
#: characters. A reason is up to ``REASON_MAX``; ``tasks.decisions`` has it whole.
STANDING_REASON_CHARS = 1000


@dataclass(frozen=True, slots=True)
class Decision:
    row: PersonDecision
    task_ids: list[uuid.UUID]
    #: Read about one task (:func:`about_task`): whether it stands on it
    #: (:func:`stands`). None where no single task was asked about.
    stands: bool | None = None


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
    it stands: one that does not closes nothing, and a person offered it in
    the interface would be offered a close the server refuses (task
    774fed68)."""
    await require_role(session, org_id, actor_id, Role.member)
    rows = (
        await session.execute(
            select(PersonDecision, stands())
            .join(PersonDecisionTask, PersonDecisionTask.decision_id == PersonDecision.id)
            .join(Task, Task.id == PersonDecisionTask.task_id)
            .where(PersonDecisionTask.task_id == task_id, PersonDecision.org_id == org_id)
            .order_by(PersonDecision.created_at.desc(), PersonDecision.id)
        )
    ).all()
    return [
        Decision(row=r, task_ids=await _tasks_of(session, r.id), stands=bool(in_force))
        for r, in_force in rows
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


class StandingDecision(BaseModel):
    """A person's decision that a task is not to be done, still in force: what
    a reader of the task is given before anything else about it."""

    decision_id: uuid.UUID = Field(
        description="What closing the task citing the decision takes, and taking it to do so."
    )
    #: The member and not the enum: the API publishes another closed set under
    #: this enum's name, and two of one name rename both in the generated types.
    kind: Literal[DecisionKind.wontfix] = Field(description="wontfix: the task is not to be done.")
    reason: str = Field(description="Why, in the person's own words.")
    reason_truncated: bool = Field(
        default=False, description="Whether the reason goes on: the task's decisions have it whole."
    )
    reason_withheld: bool = Field(
        default=False,
        description="The reason is left empty because this reader, a guest, does not read "
        "the decisions about a task.",
    )
    decided_at: dt.datetime
    decided_by: str | None = Field(default=None, description="The handle of who decided.")
    others: int = Field(
        default=0, description="How many older decisions stand on the task as well."
    )


def _by_a_person() -> ColumnElement[bool]:
    """Whether a person is on record as who took the decision, as a clause on
    :class:`PersonDecision`. Deleting an account empties the decider (ON
    DELETE SET NULL): nothing then says that a person decided."""
    return exists(
        select(Identity.id)
        .where(
            Identity.id == PersonDecision.decided_by_identity_id,
            Identity.kind == IdentityKind.user,
        )
        .correlate(PersonDecision)
    )


def stands() -> ColumnElement[bool]:
    """Whether a decision is in force on the task it lists, as a clause on
    :class:`PersonDecision`, :class:`PersonDecisionTask` and ``Task`` joined:
    a person is on record for it, it is not revoked, and it is of the round
    the task is in now. A reopen starts other work, which the decision is not
    about.

    The one statement of it, for whoever keeps the task from being worked and
    for the close that cites it (:func:`check_for_close`). With the decider
    read by the close alone, a decision whose account was deleted held the
    task from every model and closed it for none (task 76a015d2)."""
    return and_(
        _by_a_person(),
        PersonDecision.revoked_at.is_(None),
        PersonDecisionTask.work_round == Task.work_round,
    )


def decided() -> ColumnElement[bool]:
    """Whether a decision stands on the task, as a clause correlated on
    ``Task``: what the queue and the dispatch loop pass over."""
    return exists(
        select(PersonDecision.id)
        .join(PersonDecisionTask, PersonDecisionTask.decision_id == PersonDecision.id)
        .where(PersonDecisionTask.task_id == Task.id, stands())
        .correlate(Task)
    )


def _standing(task_ids: Collection[uuid.UUID]) -> Select[tuple[uuid.UUID, PersonDecision]]:
    """The decisions that stand on each task, newest first."""
    return (
        select(Task.id, PersonDecision)
        .select_from(PersonDecision)
        .join(PersonDecisionTask, PersonDecisionTask.decision_id == PersonDecision.id)
        .join(Task, Task.id == PersonDecisionTask.task_id)
        .where(Task.id.in_(task_ids), stands())
        .order_by(PersonDecision.created_at.desc(), PersonDecision.id)
    )


async def standing(
    session: AsyncSession, *, org_id: uuid.UUID, task_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, StandingDecision]:
    """The newest decision that stands on each task that has one."""
    if not task_ids:
        return {}
    rows = (await session.execute(_standing(task_ids))).all()
    handles = await identities_svc.handles_for_identities(
        session,
        org_id=org_id,
        identity_ids=[d.decided_by_identity_id for _, d in rows if d.decided_by_identity_id],
    )
    found: dict[uuid.UUID, StandingDecision] = {}
    for task_id, d in rows:
        if task_id in found:
            found[task_id].others += 1
            continue
        found[task_id] = StandingDecision(
            decision_id=d.id,
            kind=DecisionKind(d.kind),
            reason=d.reason[:STANDING_REASON_CHARS],
            reason_truncated=len(d.reason) > STANDING_REASON_CHARS,
            decided_at=d.created_at,
            decided_by=(
                handles.get(d.decided_by_identity_id) if d.decided_by_identity_id else None
            ),
        )
    return found


async def shown_to(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_ids: Collection[uuid.UUID],
) -> dict[uuid.UUID, StandingDecision]:
    """:func:`standing` as a read of the task gives it to this reader. A
    guest reads a task and not the decisions about it (:func:`about_task`
    asks for a member), so it is told that one stands and by whom, and not
    the person's words, which may be about tasks of another project."""
    found = await standing(session, org_id=org_id, task_ids=task_ids)
    if found and not role_at_least(await acting_role(session, org_id, actor_id), Role.member):
        for d in found.values():
            d.reason, d.reason_truncated, d.reason_withheld = "", False, True
    return found


async def assert_not_decided(
    session: AsyncSession, *, org_id: uuid.UUID, task_id: uuid.UUID, citing: uuid.UUID | None
) -> None:
    """Refuse a model's take, for work, of a task a decision stands on. The
    refusal carries the decision, so whoever is refused has read it.

    ``citing`` names it, and the take is then to bring the task to its close:
    from ``todo`` a workflow has no way into a checking station but through
    work, and only a checker there closes (``task_leases.assert_may_close``).
    A decision that does not stand on this task is refused as the close
    refuses it."""
    if citing is not None:
        await check_for_close(
            session,
            org_id=org_id,
            task_id=task_id,
            decision_id=citing,
            kind=DecisionKind.wontfix,
            refuse=_invalid,
        )
        return
    d = (await standing(session, org_id=org_id, task_ids=[task_id])).get(task_id)
    if d is not None:
        raise ConflictError(
            MessageCode.TASK_DECIDED_AGAINST,
            decision_id=str(d.decision_id),
            decided_at=d.decided_at.isoformat(),
            reason=short(d.reason, max_chars=STANDING_REASON_CHARS),
        )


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
    workspace, of the kind the close asks, lists this task and stands on it
    (:func:`stands`). What the refusal names is read apart; whether there is
    one is :func:`stands`' to say. A decision taken before a reopen is about
    work the reopen set aside (ninth verification of task b871a510)."""
    row = (
        await session.execute(
            select(PersonDecision, _by_a_person(), PersonDecisionTask.task_id, stands())
            .outerjoin(
                PersonDecisionTask,
                and_(
                    PersonDecisionTask.decision_id == PersonDecision.id,
                    PersonDecisionTask.task_id == task_id,
                ),
            )
            .outerjoin(Task, Task.id == PersonDecisionTask.task_id)
            .where(PersonDecision.id == decision_id, PersonDecision.org_id == org_id)
        )
    ).one_or_none()
    if row is None:
        raise refuse("decision_not_found")
    dec: PersonDecision
    dec, a_person_s, listed, in_force = row
    if dec.kind != kind.value:
        raise refuse("decision_of_another_kind")
    if not a_person_s:
        raise refuse("decision_not_a_persons")
    if dec.revoked_at is not None:
        raise refuse("decision_revoked")
    if listed is None:
        raise refuse("decision_not_about_the_task")
    if not in_force:
        raise refuse("decision_of_another_round")
    return dec
