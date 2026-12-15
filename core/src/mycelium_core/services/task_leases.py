"""Possession of a task: take it, keep it, hand it back, reclaim it.

State says where a task is; possession says who is on it and until when.
Mycelium modelled the first and not the second, and every collision
between concurrent agent sessions is that absence (migration 0017 has
the argument, including why a closed design refused a lease table and
why its own criterion selects for this one).

**The two places the exclusion actually lives, neither of which is a
check in this file.**

1. ``uq_task_leases_live``, a partial unique index on ``task_id WHERE
   released_at IS NULL``: at most one live lease per task, decided by the
   datastore.
2. ``SELECT ... FOR UPDATE OF tasks`` on the task row, taken by BOTH
   entry points before either touches the lease table: :func:`acquire` by
   id waits for it (:func:`_lock_task`), :func:`pull` from a queue takes
   it with ``SKIP LOCKED`` and passes over a task it cannot lock at once.
   The ``FOR UPDATE`` is what makes the two paths serialise against each
   other on one lock rather than against the index from two directions.

The second is load-bearing and was not obvious. Without it, ``pull``
picking a task whose expired-but-unreleased lease row still occupies the
index would insert, lose on the index, and report an empty queue while
work was waiting -- a silent false negative, which is the worst failure
shape a queue has. With the row lock, a puller cannot even select a task
another caller is acquiring, so the insert cannot lose.

``SKIP LOCKED`` also means a puller steps over a task that any other
transaction happens to be updating. That is correct rather than merely
tolerable: the task is momentarily unavailable, there are others, and
the alternative is fifteen sessions queueing behind one row lock.

**What this does not do.** It does not stop two agents editing the same
files. Mycelium is not a filesystem mutex and a lease here is advisory on
that plane: it says who holds the work, not who holds the file. The
enforceable answer there is per-agent working-tree isolation, on the
client side.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Select,
    SQLColumnExpression,
    and_,
    column,
    exists,
    func,
    or_,
    select,
    table,
    text,
    true,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from mycelium_core.config import get_settings
from mycelium_core.errors import ConflictError, DomainError, ForbiddenError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.models.identity import Identity, IdentityKind
from mycelium_core.models.membership import Role
from mycelium_core.models.person_decision import DecisionKind
from mycelium_core.models.task import Task
from mycelium_core.models.task_lease import LeaseRelease, TaskLease
from mycelium_core.models.task_move import TaskMove
from mycelium_core.models.user import User
from mycelium_core.models.workflow import CloseEvidence, WorkflowState
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import audit, readiness
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import escalations as escalations_svc
from mycelium_core.services import person_decisions as decisions_svc
from mycelium_core.services.rbac import require_role

# How many times ``pull`` re-picks after losing a candidate. It is small
# and it is stated because a bound that does not say what happens when
# it is reached is not a behaviour: on exhaustion the queue reports empty, which is the
# truthful answer -- every candidate it could see was taken by somebody
# while it looked. The row lock makes losing rare; the bound exists for
# the case where it is not.
_PULL_ATTEMPTS = 4
# How many candidates a pull skips because their take was refused (a spent
# budget) before it reports the queue empty. Bounded for the same reason:
# each skip is a savepoint and a spend read.
_PULL_REFUSALS = 16


class Holder:
    """Who is asking.

    ``worker_id`` is the discriminator and the SERVER issued it
    (``agent_workers``); the other three are what the request already
    carried. Assembled once per call rather than threaded through
    signatures, because three of the four travel on the session -- they
    are the GUCs the audit log has always read -- and only the worker is
    named by the caller, with an id it was given rather than one it
    invented.
    """

    __slots__ = ("caller", "identity_id", "token_id", "user_id", "worker_id")

    def __init__(
        self,
        *,
        worker_id: uuid.UUID | None,
        user_id: uuid.UUID,
        identity_id: uuid.UUID | None,
        caller: caller_svc.Caller,
    ) -> None:
        self.worker_id = worker_id
        self.user_id = user_id
        self.identity_id = identity_id
        self.caller = caller
        self.token_id = caller.token_id

    def holds(self, lease: TaskLease) -> bool:
        """Is this lease mine?

        Two rules, because a lease has two kinds of holder and conflating
        them would be wrong in both directions.

        A lease taken BY A WORKER is matched only by that worker. Falling
        back to "or the same identity" would make every session in this
        workspace the holder of every other session's lease, since they
        share one credential, and that is the exact failure the worker
        exists to prevent.

        A lease taken with NO worker is a person's, taken from their own
        session (the board, the REST API under their own name), and is
        matched by its user, the only identity such a caller has. A model
        never matches one: it holds only what it took under its own worker.
        Matching it by its user made an agent token of the person the
        holder of the person's lease, and the work it did under it
        belonged to no session (fourth verification of task b871a510).
        A person holding a worker is asked the first question.
        """
        if lease.holder_worker_id is not None:
            return self.worker_id is not None and lease.holder_worker_id == self.worker_id
        return (
            self.worker_id is None
            and not self.caller.is_model
            and lease.holder_user_id == self.user_id
        )

    def took_without_a_worker(self, lease: TaskLease) -> bool:
        """Is this a lease a model of my principal took with no worker,
        before a model had to name one?

        Such a lease is on record (``holder_token_id`` set, no worker), and
        :meth:`holds` matches nobody to it any more. Its principal may still
        give it back, and is told, when it renews it or moves the task under
        it, that the work needs a worker (``task.lease.needs_worker``),
        rather than that it holds nothing or that the person holds it
        (fifth verification of task b871a510). The principal, not the token,
        as ``round_author`` reads it: the token that took it may have been
        rotated since."""
        return (
            self.caller.is_model
            and lease.holder_worker_id is None
            and lease.holder_token_id is not None
            and self.identity_id is not None
            and lease.holder_identity_id == self.identity_id
        )


async def resolve_holder(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    worker_id: uuid.UUID | None,
) -> Holder:
    """Fill the holder slots from the session and the caller's worker.

    ``worker_id`` omitted is legitimate and is not a shared bucket: the
    caller is held as its user, which is the truth about a client that
    never opened a working session.

    What it must NOT do is derive a fallback from the credential, which
    is what an earlier version of this function did. Every agent session
    here shares one credential, so that fallback quietly made fifteen
    sessions one holder -- the very failure the mechanism exists to
    prevent, reintroduced by its own default.

    A worker id that does not resolve, that has been closed, or that
    another caller opened, is refused rather than ignored. A caller that believes it holds a
    session and does not is about to take a lease under an identity it
    cannot renew.

    The worker of the call (``agent_workers.declare``: the MCP argument, the
    REST header) is the holder when the verb names none, and a verb that
    names a different one is refused: possession and the record of the
    writes are one session's. A verb's own ``worker_id`` on a call that
    declared none is declared here, so the writes it makes are stamped with
    it as well (docs/adr/0115).
    """
    caller = await caller_svc.current(session)
    # The token an agent presented, over MCP or over REST. Reading the kind
    # alone took only MCP: REST publishes an agent token as ``human_api``
    # with the token as subject, and that agent was held as a person.
    token_id = caller.token_id

    identity_id = await workers_svc.caller_identity(
        session, org_id=org_id, actor_id=actor_id, token_id=token_id
    )

    # Checked once, in ``agent_workers.admit``, for every door that accepts a
    # worker. A closed worker has already given its work back; taking new
    # work under it would put a lease on a session that has announced it is
    # gone.
    worker_id = await workers_svc.call_worker(
        session, org_id=org_id, actor_id=actor_id, worker_id=worker_id
    )

    return Holder(
        worker_id=worker_id,
        user_id=actor_id,
        identity_id=identity_id,
        caller=caller,
    )


# The holder of a lease whose user was deleted: the lease stays, as spend
# and as a take (migration 0063), and names nobody.
_HOLDER_GONE = "(deleted)"


async def _now(session: AsyncSession) -> dt.datetime:
    """The clock of a possession: the database's time of this transaction.

    It is what the triggers of the lease write (``acquired_at`` at its birth,
    ``released_at`` at its end, migration 0063), so a deadline computed from
    it is the TTL granted counted from the start the row records, and a
    lease is live or expired by the same instant the row is dated by. The
    application's clock was the thirteenth verification's: a lease answered
    with the server's start and recorded with the database's, and
    ``expires_at - acquired_at`` was no longer the TTL."""
    return (await session.execute(select(func.now()))).scalar_one()


async def _ends_work(session: AsyncSession, state_id: uuid.UUID) -> bool:
    """Does entering this state end the work: terminal, or declared done
    (``closes_work``)? The same two flags ``tasks.set_state`` reads."""
    row = (
        await session.execute(
            select(WorkflowState.is_terminal, WorkflowState.closes_work).where(
                WorkflowState.id == state_id
            )
        )
    ).one_or_none()
    return row is not None and bool(row[0] or row[1])


def _ttl(ttl_seconds: int | None) -> int:
    """The TTL a caller asked for, or the default, clamped to its bounds."""
    s = get_settings()
    ttl = ttl_seconds if ttl_seconds is not None else s.task_lease_ttl_seconds
    return max(s.task_lease_min_ttl_seconds, min(int(ttl), s.task_lease_max_ttl_seconds))


async def held_by(session: AsyncSession, lease: TaskLease) -> str:
    """A name for whoever is holding a task, for the refusal message.

    Resolved server-side and put in the error's params rather than left
    to the caller, because every surface needs it and none of them can
    get it cheaply: a refused write is exactly the moment a caller has no
    second round trip to spend, and an agent reading the prose has no
    other way to learn it at all.

    The worker's own label when it gave one, its id when it did not, and
    the user's handle for a lease nobody took under a worker. Never
    nothing: "held by another worker" with no name is the message this
    exists to replace.

    The name is the database's (``task_lease_holder_name``, migration
    0098), which the refusal of a write by a worker that lost the task gives
    too, from inside a trigger: one definition for both.
    """
    await session.flush()
    name = (
        await session.execute(select(func.task_lease_holder_name(lease.id)))
    ).scalar_one_or_none()
    return name or str(lease.id)


async def live_lease(session: AsyncSession, *, task_id: uuid.UUID) -> TaskLease | None:
    """The unreleased lease row for a task, expired or not.

    "Unreleased" rather than "unexpired" on purpose: an expired row still
    occupies the unique index, so a caller deciding what to do next needs
    to see it. Ask :meth:`TaskLease.is_live` whether it still binds.
    """
    return (
        await session.execute(
            select(TaskLease).where(TaskLease.task_id == task_id, TaskLease.released_at.is_(None))
        )
    ).scalar_one_or_none()


async def _lock_task(session: AsyncSession, task_id: uuid.UUID) -> Task | None:
    """Take the task row for this transaction. See the module docstring:
    this, not the index, is what makes the two acquire paths serialise
    against each other."""
    return (
        await session.execute(
            select(Task)
            .where(Task.id == task_id, Task.deleted_at.is_(None))
            .with_for_update(of=Task)
        )
    ).scalar_one_or_none()


async def _end_leases(
    session: AsyncSession,
    *,
    lease_ids: Sequence[uuid.UUID],
    reason: LeaseRelease,
    expired_by: dt.datetime | None = None,
) -> set[uuid.UUID]:
    """End the leases that are still live, and say which ones THIS call ended.

    The one place a lease is released. ``released_at IS NULL`` is in the
    UPDATE, and the caller logs only what came back, because every path that
    ends a lease can race another one on the same row: the sweep and the
    next holder reclaiming it, the sweep and a worker closing, the sweep and
    the holder giving it back. Writing by primary key, as three of the four
    paths did, made the second writer wait on the first's row lock and then
    release the row again -- a second activity row for one release, and the
    first reason overwritten (verification of task 9d4088e9, 2026-11-16).
    Under READ COMMITTED the waiting UPDATE re-reads the row after the first
    commits, sees it released, and takes nothing.

    ``expired_by`` is for the two paths that end a lease BECAUSE its deadline
    passed, the sweep and a reclaim: the deadline goes into the same WHERE,
    so it is re-read with the row. Without it a renewal committed while the
    sweep waited on the row was ended anyway, as expired, and its holder had
    been told it was extended (third verification of task 9d4088e9). A
    release the holder or the owner asked for does not pass it: those end
    the lease whatever its deadline says.
    """
    if not lease_ids:
        return set()
    still_held: list[ColumnElement[bool]] = [
        TaskLease.id.in_(list(lease_ids)),
        TaskLease.released_at.is_(None),
    ]
    if expired_by is not None:
        still_held.append(TaskLease.expires_at <= expired_by)
    return set(
        (
            await session.execute(
                update(TaskLease)
                .where(*still_held)
                .values(
                    # Dated by the database (``task_leases_only_forward``),
                    # and read back by whoever returns the row.
                    released_at=func.now(),
                    release_reason=reason.value,
                    version=TaskLease.version + 1,
                )
                .returning(TaskLease.id)
                .execution_options(synchronize_session="fetch")
            )
        ).scalars()
    )


async def _log_expiry(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    lease_id: uuid.UUID,
    task_id: uuid.UUID,
    holder_worker_id: uuid.UUID | None,
    expires_at: dt.datetime,
) -> None:
    """The activity row for a lease that ended because its deadline passed.

    One writer for both places that end such a lease -- the sweep, and the
    next holder reclaiming it on ``acquire`` or ``pull`` -- because they
    record the same event: a session stopped answering. No actor, because
    nobody released it; the row names the worker that went silent and the
    deadline it missed. The caller that happened to find it writes its own
    ``acquire`` row next to this one.
    """
    await audit.log(
        session,
        org_id=org_id,
        actor_id=None,
        entity="task_lease",
        entity_id=lease_id,
        action="release",
        diff={
            "task_id": str(task_id),
            "reason": LeaseRelease.expired.value,
            "holder_worker_id": str(holder_worker_id) if holder_worker_id else None,
            "expired_at": expires_at.isoformat(),
        },
    )


class _Admission:
    """What :func:`_admit` grants: a task and the deadline a lease on it may
    carry. The two writes that give a lease a deadline, inserting one
    (:func:`_insert_lease`) and extending one (:func:`_extend`), take their
    deadline from here and from nowhere else, so neither can be reached by
    a door that did not ask (fourth verification of tasks b871a510 and
    f17b0650: renewing and taking again what one holds extended the lease
    without asking, for a model with no worker and on a waiting task)."""

    __slots__ = ("budget_spent_before", "expires_at", "task_id", "ttl_seconds")

    def __init__(
        self,
        *,
        task_id: uuid.UUID,
        expires_at: dt.datetime,
        ttl_seconds: int,
        budget_spent_before: int | None,
    ) -> None:
        self.task_id = task_id
        self.expires_at = expires_at
        # Kept on the row, so the worker's activity can push the deadline
        # again within the same grant (migration 0098).
        self.ttl_seconds = ttl_seconds
        self.budget_spent_before = budget_spent_before


async def _extend(
    session: AsyncSession, *, lease: TaskLease, now: dt.datetime, admission: _Admission
) -> bool:
    """Push the deadline of a lease that is still unreleased to what
    ``admission`` granted. False when it was ended between the caller's
    read and this write.

    The mirror of :func:`_end_leases`, and conditional for the same reason:
    renewing and the idempotent re-acquire wrote by primary key, so a lease
    the sweep had just ended got a new deadline on a released row, and the
    caller was told it held a task nobody held (third verification of task
    9d4088e9).
    """
    if admission.task_id != lease.task_id:
        raise ValueError("an admission is for the task it was asked on")
    await session.flush()
    extended = (
        await session.execute(
            update(TaskLease)
            .where(TaskLease.id == lease.id, TaskLease.released_at.is_(None))
            .values(
                expires_at=admission.expires_at,
                renewed_at=now,
                ttl_seconds=admission.ttl_seconds,
                budget_spent_before=admission.budget_spent_before,
                version=TaskLease.version + 1,
            )
            .returning(TaskLease.id)
            .execution_options(synchronize_session="fetch")
        )
    ).scalar_one_or_none()
    await session.refresh(lease)
    return extended is not None


async def _reclaim_expired(session: AsyncSession, *, lease: TaskLease, now: dt.datetime) -> bool:
    """Release an expired row so the index is free for the next holder.
    True when the index is free, whoever freed it.

    Called with the task row already locked, so no second caller can be
    reclaiming the same row concurrently. Logged like the sweep's releases:
    whether the sweep or the next holder gets there first is timing, and
    the activity log must not depend on it.

    The holder's own renewal does not take the task lock, so it can land
    between the caller's read and this write. The deadline is re-checked in
    the UPDATE, and a lease renewed in that window is left alone: False,
    and the caller treats the task as held.
    """
    await session.flush()
    if lease.id not in await _end_leases(
        session, lease_ids=[lease.id], reason=LeaseRelease.expired, expired_by=now
    ):
        await session.refresh(lease)
        # Released: the sweep ended it first, and logged it. Unreleased:
        # its holder renewed it, and it binds again.
        return lease.released_at is not None
    await _log_expiry(
        session,
        org_id=lease.org_id,
        lease_id=lease.id,
        task_id=lease.task_id,
        holder_worker_id=lease.holder_worker_id,
        expires_at=lease.expires_at,
    )
    return True


async def _insert_lease(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID,
    state_id: uuid.UUID,
    holder: Holder,
    admission: _Admission,
) -> TaskLease:
    if admission.task_id != task_id:
        raise ValueError("an admission is for the task it was asked on")
    lease = TaskLease(
        org_id=org_id,
        task_id=task_id,
        state_id=state_id,
        holder_worker_id=holder.worker_id,
        holder_user_id=holder.user_id,
        holder_identity_id=holder.identity_id,
        holder_token_id=holder.token_id,
        # The start, the round and the station flag are the database's
        # (``task_leases_only_forward`` writes them at the row's birth) and
        # come back with the insert (``eager_defaults``): the deadline was
        # computed from the same transaction's time, so it is the TTL
        # granted counted from the start recorded.
        expires_at=admission.expires_at,
        ttl_seconds=admission.ttl_seconds,
        budget_spent_before=admission.budget_spent_before,
        # Monotone per task and never reset (``_next_fence``).
        fence=await _next_fence(session, task_id),
    )
    session.add(lease)
    await session.flush()
    return lease


async def _admit(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    holder: Holder,
    now: dt.datetime,
    ttl_seconds: int | None,
    extending: TaskLease | None = None,
) -> _Admission:
    """Whether ``holder`` may hold the task, and until when: the admission,
    or a refusal. ``extending`` is the lease the holder already has, when it
    renews or takes again what it holds; None is a take. Asked before every
    write that gives a lease a deadline, which takes its deadline from the
    admission (``_insert_lease``, ``_extend``), and by the take-and-close of
    ``pull``, which writes no lease, so what holding a task requires is said
    once and cannot be skipped by a door that forgot it (third and fourth
    verification of tasks b871a510 and f17b0650: pull handed out a task
    acquire refused, then renew extended what acquire refused).

    - A model takes under a worker. A lease with no worker is held by the
      credential, and the work done under it belongs to no session; the
      round's authors then had to be every session of that principal
      (``round_author``). A person's own session still takes without one.
    - At a take, what the task has spent is counted, and a spent budget
      escalates. A task waiting for a person is neither taken nor extended
      by a model (theory/Escalate.sym, MRENEW).
    - A model taking is granted no more than the budget in seconds leaves
      (``escalations.seconds_left``): a deadline past it would be spent
      before anything could refuse it. A model extending past the budget
      is refused, its possession ended and the task returned to a person
      (``escalations.refuse_renewal``). A person is not stopped by the
      budget, which bounds the agents.
    """
    if holder.caller.is_model and holder.worker_id is None:
        raise ForbiddenError(MessageCode.LEASE_NEEDS_WORKER)
    if extending is None:
        await escalations_svc.after_spend(
            session, org_id=org_id, actor_id=actor_id, task_id=task_id
        )
    await escalations_svc.assert_not_waiting(session, task_id=task_id)
    ttl = _ttl(ttl_seconds)
    expires_at = now + dt.timedelta(seconds=ttl)
    spent_before: int | None = None
    if holder.caller.is_model:
        spent_before = await escalations_svc.spent_by_others(
            session, task_id=task_id, lease_id=extending.id if extending is not None else None
        )
        if extending is None:
            left = await escalations_svc.seconds_left(session, task_id=task_id)
            if left is not None:
                expires_at = min(expires_at, now + dt.timedelta(seconds=left))
        else:
            over = await escalations_svc.renewal_over_budget(
                session, lease=extending, until=expires_at
            )
            if over is not None:
                await escalations_svc.refuse_renewal(
                    session, org_id=org_id, actor_id=actor_id, lease=extending, detail=over
                )
    return _Admission(
        task_id=task_id,
        expires_at=expires_at,
        ttl_seconds=ttl,
        budget_spent_before=spent_before,
    )


async def _take(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    state_id: uuid.UUID,
    holder: Holder,
    now: dt.datetime,
    ttl_seconds: int | None,
) -> TaskLease:
    """Take possession, as :func:`_admit` allows (``pull``)."""
    admission = await _admit(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        holder=holder,
        now=now,
        ttl_seconds=ttl_seconds,
    )
    return await _insert_lease(
        session,
        org_id=org_id,
        task_id=task_id,
        state_id=state_id,
        holder=holder,
        admission=admission,
    )


async def _next_fence(session: AsyncSession, task_id: uuid.UUID) -> int:
    """One past the highest fence this task has ever issued.

    Monotone per task and never reset, so a holder reclaimed long ago
    carries a number that can no longer match. Counted over released rows
    too, which is the point: the reclaimed holder's own row is released.
    """
    highest = (
        await session.execute(select(func.max(TaskLease.fence)).where(TaskLease.task_id == task_id))
    ).scalar_one_or_none()
    return int(highest or 0) + 1


async def acquire(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    worker_id: uuid.UUID | None = None,
    ttl_seconds: int | None = None,
    preempt: bool = False,
) -> TaskLease:
    """Take possession of one named task.

    Idempotent for the same worker: re-acquiring a lease you already hold
    extends it rather than failing, because a session that lost its reply
    to a timeout must be able to retry without having to know whether the
    first call landed.

    ``preempt`` is the owner taking a task back from whoever holds it.
    Owner-gated like the other privileged task operations, and recorded
    as its own release reason so a sweep's numbers stay a measure of
    sessions that died rather than of decisions somebody took.
    """
    await require_role(session, org_id, actor_id, Role.member)
    now = await _now(session)
    holder = await resolve_holder(session, org_id=org_id, actor_id=actor_id, worker_id=worker_id)

    task = await _lock_task(session, task_id)
    if task is None:
        raise NotFoundError(MessageCode.TASK_NOT_FOUND)

    existing = await live_lease(session, task_id=task_id)
    mine = existing if existing is not None and holder.holds(existing) else None
    # Asked before anything else, whatever is found on the task: a caller
    # that may not hold it is told so rather than who else holds it.
    admission = await _admit(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        holder=holder,
        now=now,
        ttl_seconds=ttl_seconds,
        extending=mine,
    )
    if existing is not None:
        if mine is not None:
            # Mine already: extend, do not fail. Same row, so the fence
            # does not move -- nobody else ever held it. Extending is
            # renewing, admitted as a renewal is.
            if await _extend(session, lease=mine, now=now, admission=admission):
                return mine
            # The sweep ended it between the read and the write. The task
            # row is locked here, so nobody else can have taken it since:
            # take it again as a new possession, admitted as one, with a new
            # fence and its own acquire row, below.
            admission = await _admit(
                session,
                org_id=org_id,
                actor_id=actor_id,
                task_id=task_id,
                holder=holder,
                now=now,
                ttl_seconds=ttl_seconds,
            )
        elif holder.took_without_a_worker(existing):
            # Taken by my principal with no worker, before a worker was
            # asked for: given back, and taken again below under the worker
            # ``_admit`` has just required.
            await release(
                session,
                org_id=org_id,
                actor_id=actor_id,
                task_id=task_id,
                reason=LeaseRelease.explicit,
                require_holder=False,
            )
        elif existing.is_live(now):
            if not preempt:
                raise ConflictError(
                    MessageCode.LEASE_HELD_BY_OTHER,
                    holder=await held_by(session, existing),
                    expires_at=existing.expires_at.isoformat(),
                )
            await require_role(session, org_id, actor_id, Role.owner)
            # Through ``release`` so the preempted lease gets its own
            # activity row; only the new holder's ``acquire`` was written
            # before, and the one interrupted was nowhere.
            await release(
                session,
                org_id=org_id,
                actor_id=actor_id,
                task_id=task_id,
                reason=LeaseRelease.preempted,
                require_holder=False,
            )
        elif not await _reclaim_expired(session, lease=existing, now=now):
            raise ConflictError(
                MessageCode.LEASE_HELD_BY_OTHER,
                holder=await held_by(session, existing),
                expires_at=existing.expires_at.isoformat(),
            )

    lease = await _insert_lease(
        session,
        org_id=org_id,
        task_id=task_id,
        state_id=task.state_id,
        holder=holder,
        admission=admission,
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task_lease",
        entity_id=lease.id,
        action="acquire",
        diff={"task_id": str(task_id), "worker_id": str(holder.worker_id)},
    )
    return lease


def _unheld(now: dt.datetime) -> Any:
    """The predicate for "nobody is on this task".

    Expired-and-unreleased counts as unheld, which is why ``pull`` must
    reclaim before it inserts: the row is still in the unique index even
    though this predicate has stopped seeing it.
    """
    return ~exists().where(
        and_(
            TaskLease.task_id == Task.id,
            TaskLease.released_at.is_(None),
            TaskLease.expires_at > now,
        )
    )


def _not_my_round(holder: Holder) -> Any:
    """Tasks whose work of this round this worker did not author
    (:func:`round_author`), so the queue of a checking station does not hand
    a worker a task the close would then refuse it.

    A caller with no worker is excluded from nothing, which is correct
    and is not a hole: it has never held anything under a worker, so there
    is nothing of its own to skip. The rule constrains the sessions it can
    actually tell apart.
    """
    if holder.worker_id is None:
        return true()
    # Nor a round no model may close: it waits for the person instead
    # (``escalations.waiting_for_a_person``).
    return and_(~round_author(holder.worker_id), ~round_needs_person())


async def pull(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    state_id: uuid.UUID,
    worker_id: uuid.UUID | None = None,
    ttl_seconds: int | None = None,
    transition_to: uuid.UUID | None = None,
    tag_id: uuid.UUID | None = None,
    assignee_id: uuid.UUID | None = None,
    exclude_own_handoffs: bool = True,
) -> tuple[Task, TaskLease]:
    """Take the next unheld task in a station, in one round trip.

    This is the call that removes the pile-up. Today every session reads
    a deterministic ranking and then writes, and fifteen sessions asking
    a deterministic ranking the same question get the same answer; the
    gap between the read and the write is all the room the collision
    needs. Here the choosing and the taking are one statement under one
    row lock.

    The ordering is ``list_tasks``'s default, unchanged and on purpose:
    the head of the queue has to be the head of the list an agent was
    shown, or the two surfaces disagree about what "next" means.

    ``exclude_own_handoffs`` is the verification rule (see
    :func:`_not_my_round`), and it defaults ON. It applies where the rule
    does, pulling from a checking station: anywhere else a worker taking
    work it did before is doing the work again, which is what a task sent
    back from a station is for. The name predates the rule it now applies
    (docs/adr/0102) and stays, because callers send it.

    Its precondition is not what it first looks like. It is not that
    every agent has its own identity: the predicate keys on the WORKER
    id, so distinct workers are enough and two sessions on one assistant
    already satisfy it as long as each names itself. What would break it
    is callers that omit ``worker_id`` and fall back to the credential,
    because then every checker really is the author and every check is
    refused. Provisioning one credential per agent closes that too, by
    making the fallback itself distinct -- which is why it is on by
    default here and not before that provisioning existed.

    It stays a parameter because a caller reprocessing its own work
    deliberately (a re-check after a fix, a single-agent workspace) has a
    legitimate reason to turn it off, and that is a decision for the
    caller rather than a state of the world.

    Pulling from a state that AWAITS A START (``awaits_start``, the initial
    state among them) is starting work, so a task a dependency still holds
    back is skipped there (``readiness``). From any other station the task
    has already been started, and what holds a start back no longer applies
    to it. Keyed on the initial state before migration 0088, a runner
    pulling from a ``ready`` state after ``todo`` took a task whose
    predecessor was unfinished.
    """
    await require_role(session, org_id, actor_id, Role.member)
    holder = await resolve_holder(session, org_id=org_id, actor_id=actor_id, worker_id=worker_id)
    flags = (
        await session.execute(
            select(WorkflowState.awaits_start, WorkflowState.checks_work).where(
                WorkflowState.id == state_id
            )
        )
    ).one_or_none()
    starting, at_station = (bool(flags[0]), bool(flags[1])) if flags is not None else (False, False)

    # Candidates a take refused (a spent budget): skipped, not retried, so
    # one such task does not empty the queue for everybody behind it.
    refused: list[uuid.UUID] = []
    for _ in range(_PULL_ATTEMPTS + _PULL_REFUSALS):
        now = await _now(session)
        stmt: Select[Any] = (
            select(Task.id)
            .where(
                Task.id.not_in(refused) if refused else true(),
                Task.state_id == state_id,
                Task.deleted_at.is_(None),
                Task.is_archived.is_(False),
                _unheld(now),
                # Nobody is handed a task waiting for a person's decision.
                ~escalations_svc.waiting(),
            )
            .order_by(Task.priority.asc(), Task.created_at.desc(), Task.id.asc())
            .limit(1)
            .with_for_update(of=Task, skip_locked=True)
        )
        if tag_id is not None:
            from mycelium_core.models.task_tag import TaskTag

            stmt = stmt.where(
                exists().where(and_(TaskTag.task_id == Task.id, TaskTag.tag_id == tag_id))
            )
        if assignee_id is not None:
            stmt = stmt.where(Task.assignee_id == assignee_id)
        if exclude_own_handoffs and at_station:
            stmt = stmt.where(_not_my_round(holder))
        if starting:
            stmt = stmt.where(~readiness.held_back(Task.id))

        candidate_id = (await session.execute(stmt)).scalar_one_or_none()
        if candidate_id is None:
            raise NotFoundError(MessageCode.LEASE_QUEUE_EMPTY)

        # The row is locked for this transaction, so nothing else can be
        # acquiring it. An expired row may still hold the index: release
        # it before inserting, or the insert loses and the queue lies
        # about being empty.
        stale = await live_lease(session, task_id=candidate_id)
        if stale is not None:
            if stale.is_live(now):
                # Only reachable if the lease was taken between the
                # predicate and the lock, which the lock is supposed to
                # prevent; treat it as a lost candidate and re-pick
                # rather than asserting it cannot happen.
                continue
            if not await _reclaim_expired(session, lease=stale, now=now):
                continue  # renewed by its holder meanwhile: a lost candidate

        task = await _lock_task(session, candidate_id)
        if task is None:
            continue

        target = transition_to if transition_to != task.state_id else None
        # Asked in a savepoint: refused (a spent budget, which opens an
        # escalation the refusal must not keep, as acquire's refusal does
        # not), the candidate is skipped and the next one tried.
        try:
            async with session.begin_nested():
                if target is not None and await _ends_work(session, target):
                    # A move that ends the work is left without a lease on
                    # purpose: ``assert_may_close`` must find none, and refuse
                    # the take-and-close in one call. Admitted all the same.
                    await _admit(
                        session,
                        org_id=org_id,
                        actor_id=actor_id,
                        task_id=task.id,
                        holder=holder,
                        now=now,
                        ttl_seconds=ttl_seconds,
                    )
                else:
                    # Taken where it was found, then moved: the same two acts
                    # as take and set_state, so the move is recorded as this
                    # worker passing the task on, a handoff lease and a
                    # handoff move, like any other. Moving it
                    # before any lease existed recorded nobody, and a task
                    # pulled into a checking station could then be closed by
                    # no agent at all.
                    first = await _take(
                        session,
                        org_id=org_id,
                        actor_id=actor_id,
                        task_id=task.id,
                        state_id=task.state_id,
                        holder=holder,
                        now=now,
                        ttl_seconds=ttl_seconds,
                    )
        except ConflictError:
            refused.append(task.id)
            continue

        if target is None:
            lease = first
        else:
            from mycelium_core.services import tasks as tasks_svc

            await tasks_svc.set_state(
                session,
                org_id=org_id,
                actor_id=actor_id,
                task_id=task.id,
                expected_version=task.version,
                state_id=target,
                # The worker that pulls is the one moving it: checked as such
                # on a close (``assert_may_close``) and recorded on the move.
                worker_id=holder.worker_id,
                _lease_checked=True,
            )
            await session.refresh(task)
            lease = await _take(
                session,
                org_id=org_id,
                actor_id=actor_id,
                task_id=task.id,
                state_id=target,
                holder=holder,
                now=now,
                ttl_seconds=ttl_seconds,
            )
        await audit.log(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="task_lease",
            entity_id=lease.id,
            action="pull",
            diff={"task_id": str(task.id), "worker_id": str(holder.worker_id)},
        )
        return task, lease

    # Every candidate visible in this window was taken by somebody else
    # while we looked at it. "Empty" is the truthful answer, and the
    # bound is declared at _PULL_ATTEMPTS.
    raise NotFoundError(MessageCode.LEASE_QUEUE_EMPTY)


async def renew(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    worker_id: uuid.UUID | None = None,
    ttl_seconds: int | None = None,
    fence: int | None = None,
) -> TaskLease:
    """Push the deadline out on a lease you hold.

    ``fence`` is optional and checked when given: a holder that was
    reclaimed, came back and is renewing on the strength of what it
    remembers gets :data:`MessageCode.LEASE_FENCE_STALE` instead of
    extending somebody else's possession.
    """
    await require_role(session, org_id, actor_id, Role.member)
    now = await _now(session)
    holder = await resolve_holder(session, org_id=org_id, actor_id=actor_id, worker_id=worker_id)
    lease = await live_lease(session, task_id=task_id)
    if lease is not None and holder.took_without_a_worker(lease):
        raise ForbiddenError(MessageCode.LEASE_NEEDS_WORKER)
    if lease is None or not holder.holds(lease):
        raise ConflictError(MessageCode.LEASE_NOT_HELD)
    if fence is not None and int(fence) != int(lease.fence):
        raise ConflictError(MessageCode.LEASE_FENCE_STALE, holder=await held_by(session, lease))
    # Admitted as taking again what one holds is (``acquire``): a model
    # under its worker, not on a task waiting for a person, not past the
    # budget.
    admission = await _admit(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        holder=holder,
        now=now,
        ttl_seconds=ttl_seconds,
        extending=lease,
    )
    # Expired but not yet swept is still ours on the index, and renewing it
    # is safe because nobody could have taken it. Swept meanwhile is not:
    # the conditional write says which of the two it found.
    if not await _extend(session, lease=lease, now=now, admission=admission):
        raise ConflictError(MessageCode.LEASE_NOT_HELD)
    return lease


async def release(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    reason: LeaseRelease,
    worker_id: uuid.UUID | None = None,
    require_holder: bool = True,
) -> TaskLease | None:
    """Hand a task back. Returns None when nothing was held.

    ``require_holder=False`` is the internal path used by the state
    transition hook, which has already established who may move the task
    and must not refuse the release afterwards: refusing there would
    leave a task in a new state with a lease naming the old one, which is
    worse than either outcome it was trying to protect.
    """
    lease = await live_lease(session, task_id=task_id)
    if lease is None:
        return None
    if require_holder:
        holder = await resolve_holder(
            session, org_id=org_id, actor_id=actor_id, worker_id=worker_id
        )
        if not holder.holds(lease) and not holder.took_without_a_worker(lease):
            raise ForbiddenError(MessageCode.LEASE_NOT_HELD)
    await session.flush()
    if lease.id not in await _end_leases(session, lease_ids=[lease.id], reason=reason):
        # Ended between the read and the write -- by the sweep, after its
        # deadline passed. Nothing was held any more, which is what this
        # function returns None for; the release that happened is logged
        # by whoever made it, with its own reason.
        await session.refresh(lease)
        return None
    # Read back as the database dated it, for whoever returns it.
    await session.refresh(lease)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task_lease",
        entity_id=lease.id,
        action="release",
        diff={"task_id": str(task_id), "reason": reason.value},
    )
    if require_holder:
        # The possession ended here counts against the task's budget. The
        # transition hook's release is counted by the move that made it.
        await escalations_svc.after_spend(
            session, org_id=org_id, actor_id=actor_id, task_id=task_id
        )
    return lease


async def release_all_for_worker(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    worker_id: uuid.UUID,
) -> list[uuid.UUID]:
    """Give back everything one worker holds. Returns the task ids.

    The fast half of recovery. A session being shut down knows its work
    has stopped, so its tasks are free immediately instead of waiting out
    a deadline that exists for the case where nobody knows anything. The
    slow half is the sweep, for a session that died without saying so;
    the outcome is identical and neither needs a person.

    ``explicit`` rather than ``expired``, so the sweep's count stays a
    measure of sessions that died rather than of sessions that ended.
    """
    rows = (
        await session.execute(
            select(TaskLease.id, TaskLease.task_id).where(
                TaskLease.org_id == org_id,
                TaskLease.holder_worker_id == worker_id,
                TaskLease.released_at.is_(None),
            )
        )
    ).all()
    if not rows:
        return []
    ended = await _end_leases(session, lease_ids=[r[0] for r in rows], reason=LeaseRelease.explicit)
    await session.flush()
    rows = [r for r in rows if r[0] in ended]
    for _lease_id, task_id in rows:
        await audit.log(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="task_lease",
            entity_id=_lease_id,
            action="release",
            diff={"task_id": str(task_id), "reason": LeaseRelease.explicit.value},
        )
    return [r[1] for r in rows]


async def preempt(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
) -> TaskLease | None:
    """Owner: take a held task back, freeing it. Returns the lease that
    was ended, or None when nothing was held.

    Distinct from ``acquire(preempt=True)``, which takes the task FOR the
    caller, and the difference is what somebody actually wants. A person
    looking at a board and finding a task held by a session that is not
    coming back wants it AVAILABLE, not assigned to their browser tab --
    which would need the tab to hold a lease it will never release when
    the window closes, trading one stuck task for another.

    Owner-gated, like the other privileged task operations: interrupting
    a worker that may still be running is a decision, and the release
    reason records it as one so the sweep's numbers stay a count of
    sessions that died.
    """
    await require_role(session, org_id, actor_id, Role.owner)
    lease = await live_lease(session, task_id=task_id)
    if lease is None:
        return None
    return await release(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        reason=LeaseRelease.preempted,
        require_holder=False,
    )


async def assert_may_move(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    worker_id: uuid.UUID | None = None,
) -> TaskLease | None:
    """Refuse a state transition by somebody who is not holding the task.

    An unheld task is movable by anyone, which keeps every path that
    predates possession working: the web UI, the scheduler, and a
    dispatched run. An agent credential, the CLI's included, is the
    exception below. Possession constrains only what it actually covers,
    and a lease nobody took covers nothing.

    **The owner exemption is narrower than "the owner", and the first
    version of it was useless.** Somebody has to be able to unstick a
    workspace without waiting out a deadline, and that somebody is the
    person whose workspace it is. But exempting `task.owner_id ==
    actor_id` exempts the AGENTS too: they authenticate as that same
    user, and in a workspace where one person owns every task the
    exemption swallowed the whole rule. So it is narrowed by the kind of
    credential (``services.caller``): the person's own session takes it, and
    so does the server acting for itself. An agent token over MCP or REST, a
    dispatched run and a Telegram turn do not, whoever they authenticate as,
    because each of them is a model deciding to take somebody else's work.
    """
    lease = await live_lease(session, task_id=task_id)
    if lease is None or not lease.is_live(await _now(session)):
        # Nobody holds it, which used to end the question: a task nobody
        # holds was movable by anyone, and that is still true of every
        # caller that is not an agent credential.
        #
        # It is no longer true of one that is, and the measurement is why.
        # Possession was voluntary, so an agent that never took a task
        # moved it anyway and appeared nowhere: two holders across
        # twenty-five tasks in a working state on 2026-09-18, and the
        # twenty-three others were not refusals but sessions that had
        # never been told. Saying it in the instructions is the cheap
        # half; this is the half that cannot be skipped, because the
        # failure it prevents is SILENT -- two sessions doing the same
        # work, each believing the task free, neither ever learning
        # otherwise.
        #
        # Scoped by the discriminator this module already trusts for the
        # owner exemption: a credential, not a person. A human at the
        # board, a dispatched agent run and the scheduler all keep
        # moving tasks they never took, which is what ADR-0063 protected
        # and is still protected here.
        required = get_settings().task_lease_required_for_agents
        # The worker a move names is the caller's own and open, whatever the
        # setting: the move is recorded under it (``arm_move``), and an
        # unchecked id would make another caller's worker the author of
        # work it never did (sixth verification of task b871a510).
        if required or worker_id is not None:
            holder = await resolve_holder(
                session, org_id=org_id, actor_id=actor_id, worker_id=worker_id
            )
            if required and holder.token_id is not None:
                raise ConflictError(MessageCode.LEASE_REQUIRED)
        return lease
    holder = await resolve_holder(session, org_id=org_id, actor_id=actor_id, worker_id=worker_id)
    if holder.holds(lease):
        return lease
    if holder.took_without_a_worker(lease):
        raise ForbiddenError(MessageCode.LEASE_NEEDS_WORKER)
    if not holder.caller.is_model:
        owner_id = (
            await session.execute(select(Task.owner_id).where(Task.id == task_id))
        ).scalar_one_or_none()
        if owner_id is not None and owner_id == actor_id:
            return lease
    raise ConflictError(
        MessageCode.LEASE_HELD_BY_OTHER,
        holder=await held_by(session, lease),
        expires_at=lease.expires_at.isoformat(),
    )


async def mover_principal(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, caller: caller_svc.Caller
) -> tuple[uuid.UUID | None, bool]:
    """The identity a caller acts for, and whether the server could name
    one. The principal of a token is the assistant's identity for an
    assistant's token and the person's for any other
    (``agent_workers.caller_identity``, what a worker records as who opened
    it); of a Telegram turn, the person's; of a dispatched run, the one
    fixed when it started (``AgentRun.principal_identity_id``, written by
    ``agent_runtime.start_run``): the assistant the task was assigned to, or
    the workspace's runtime. Read from the run and not from the task, so a
    reassignment after the run moved the task does not change whose work it
    was. A run nothing started, and any other model with no token, acts for
    nobody the server can name: (None, False). A person and the system are
    named by their user, for the record only."""
    if caller.kind == "agent_run":
        from mycelium_core.models.agent_run import AgentRun

        if caller.subject_id is None:
            return None, False
        principal = (
            await session.execute(
                select(AgentRun.principal_identity_id).where(AgentRun.id == caller.subject_id)
            )
        ).scalar_one_or_none()
        return principal, principal is not None
    if caller.cls is caller_svc.CallerClass.agent and caller.token_id is None:
        return None, False
    identity = await workers_svc.caller_identity(
        session, org_id=org_id, actor_id=actor_id, token_id=caller.token_id
    )
    return identity, identity is not None


async def arm_move(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    handed_over: bool = False,
) -> None:
    """Say who is about to move ``task_id``: the principal the database
    records the move under (``TaskMove``, which :func:`round_author` reads),
    and whether the move is the call's worker handing the task into a
    checking station. Call it right before the write of ``tasks.state_id``.

    The worker is not an argument. The database records the move under the
    worker of the call, ``app.current_worker`` (migration 0084), the setting
    ``agent_workers.declare`` sets once per transaction and every revision of
    the same call is stamped from (``agent_workers.call_worker`` answers it).
    It took one here, filled by hand on each path, and a change of project
    (``tasks.realign_state``) armed none while the revisions of the same
    PATCH named the extension's worker (second verification of task
    06283377): no caller can now name a worker other than the call's.

    The record itself is written by the database (trigger
    ``trg_tasks_record_move``, migration 0063), on every change of state:
    the moves a caller chose (``tasks.set_state``), the ones a change of
    workflow caused (``tasks.realign_state``), and any path written later.
    The round, the station flag of the state the move left and the caller's
    class it reads from the row and the session, and the worker from the
    call's; the principal only the service knows, and passes it in settings
    scoped to the transaction and to this task, which the trigger spends. A
    write that did not arm them is recorded with no worker and with a
    principal nobody named, which leaves the round to a person."""
    caller = await caller_svc.current(session)
    principal, _ = await mover_principal(session, org_id=org_id, actor_id=actor_id, caller=caller)
    await session.execute(
        text(
            "SELECT set_config('app.move_task', :t, true),"
            "       set_config('app.move_principal', :p, true),"
            "       set_config('app.move_handed_over', :h, true)"
        ),
        {
            "t": str(task_id),
            "p": str(principal) if principal is not None else "",
            # The trigger records a handoff only under a worker.
            "h": "true" if handed_over else "",
        },
    )


def round_author(worker_id: uuid.UUID | SQLColumnExpression[uuid.UUID]) -> ColumnElement[bool]:
    """Whether ``worker_id`` is an author of the work of the task's current
    round, as a clause correlated on ``Task``. The one statement of who may
    not check the work, read by the close (:func:`assert_may_close`), by
    the queue (:func:`pull`) and by the record of a verification, which
    passes a column to list the authors (``verifications.round_authors``),
    so the three cannot disagree about it.

    Every fact it reads is a row of ``task_moves``, which the application
    may insert and read but never update or delete (migration 0060): a
    possession taken (``kind`` ``take``, written by the insert of the
    lease), a change of state (``move``) and a handoff (``handoff``), for
    the task's round, ``Task.work_round``, and the handoff for its state,
    ``Task.state_id``. The clause is monotone in those rows, and the round
    moves by one only with a reopen, for every session (trigger
    ``tasks_round_only_on_reopen``, migration 0063), so no write the
    application can make takes an author away: a lease deleted or rewritten
    leaves its take, nothing clears a handoff, and the round does not move
    past its authors (tenth verification of task b871a510: one UPDATE of the
    handoff column and two DELETEs erased an author; eleventh: one UPDATE of
    the round). A change of state is a move like any other, recorded by the
    database whoever makes it; it can leave a handoff into another station
    behind, which is the station's rule, not an erasure: the worker's
    possession outside a station is a take of the round all the same.

    An author is a worker that held the task in a state that is not a
    checking station during the current round (``Task.work_round``, which a
    reopen moves on), or that handed it, in this round, into the station it
    is in now. Holding it in a station is checking,
    not authoring: a checker that sent the work back is not its author, and
    may check the rework. Holding it anywhere else is: a worker that took a
    task from the queue, did it and saw a person move it into the station
    is its author all the same, which is the hole the handoff requirement
    was closing before this replaced it.

    A model no longer takes a task without a worker (``_admit``), but leases
    taken that way are on record, and one makes an author of every worker
    of its PRINCIPAL: the identity the lease was taken as
    (``holder_identity_id``), which is the assistant's for an assistant's
    token and the person's for any other token, against the identity the
    closing worker was opened as (``opened_by_identity_id``). Not the token:
    a token is rotated, revoked and reissued (an assistant's secret, a
    person's CLI login after a logout), and each time the new credential was
    a stranger to the round and closed its own work (found by the first,
    second and third verifications of task b871a510). The principal is
    coarser than the session, so every session of that assistant or person
    is an author of that round: the work cannot be told apart by session
    once it was done with none. A person's own lease, taken with no token,
    is a person's work and makes no worker an author.

    A model's move of the task out of a state that was not a checking
    station is work too (``TaskMove``, :func:`arm_move`): a dispatched run
    and a Telegram turn move a task they do not hold, and the leases alone
    made nobody the author of that work (fifth verification of task
    b871a510). A move under a worker makes that worker an author; a move
    with no worker makes an author of every worker of its principal, as a
    lease with no worker does. So does a move under a worker the server
    minted for the execution (``agent_workers.mint_hosted``): that worker
    names the run or the turn, and nobody can close anything as it, so the
    work it did is attributed to the principal the execution acted for as
    well, or an assistant's own session would close what its dispatched run
    did (verification of task 06283377, once the run's move named its
    worker). A person's move is the person's work, and makes no worker an
    author.

    A move by a model whose principal nobody named makes no worker an
    author: its work cannot be told apart from anybody's, and naming every
    worker of the workspace told a checker that never saw the task that it
    had authored it, and recorded it so (sixth verification). Such a round
    is :func:`round_needs_person` instead: no model closes it.

    What it cannot see: work done without taking the task and without
    moving it. The same model behind a second worker is not seen either
    (docs/adr/0102)."""
    # Whether the task was held in a station is what was true when it was
    # taken (``TaskLease.in_station``, copied to the take's
    # ``from_station``), not what the state is now: a person flagging a
    # working state as a station later must not turn the work done in it
    # into checking.
    closer = aliased(AgentWorker, name="closer")
    # Correlated on everything but the alias: given a column (the list of
    # authors), the worker it names is the outer query's row.
    closer_identity = (
        select(closer.opened_by_identity_id)
        .where(closer.id == worker_id)
        .correlate_except(closer)
        .scalar_subquery()
    )
    # A row whose work is its principal's: taken or moved with no worker, or
    # under the worker a hosted execution was minted, which is nobody's
    # session to close as.
    hosted = aliased(AgentWorker, name="hosted_mover")
    principals_work = and_(
        or_(
            TaskMove.worker_id.is_(None),
            exists().where(hosted.id == TaskMove.worker_id, hosted.hosted_kind.is_not(None)),
        ),
        TaskMove.principal_identity_id == closer_identity,
    )
    # A take names a principal only for a lease taken with a token (the
    # trigger that writes it): a person's own lease is the person's work.
    held_in_this_round = exists().where(
        and_(
            TaskMove.task_id == Task.id,
            TaskMove.kind == "take",
            TaskMove.work_round == Task.work_round,
            TaskMove.from_station.is_(False),
            or_(TaskMove.worker_id == worker_id, principals_work),
        )
    )
    moved_in_this_round = exists().where(
        and_(
            TaskMove.task_id == Task.id,
            TaskMove.kind == "move",
            TaskMove.work_round == Task.work_round,
            TaskMove.from_station.is_(False),
            TaskMove.mover_class.in_(_MODEL_CLASSES),
            or_(TaskMove.worker_id == worker_id, principals_work),
        )
    )
    # Every handoff into the station the task is in, in this round, not
    # only the last move: a predicate that read "the last move" would let
    # an appended row take an author away.
    handed_over_in_this_round = handed_over_into_station().where(TaskMove.worker_id == worker_id)
    return or_(
        handed_over_in_this_round.exists(),
        held_in_this_round,
        moved_in_this_round,
    )


def handed_over_into_station() -> Select[tuple[uuid.UUID | None]]:
    """The workers that handed the task, in its current round, into the
    checking station it is in now, as a query correlated on ``Task``
    (``TaskMove.kind`` ``handoff``). Read by :func:`round_author` and by the
    close, which names one in its record."""
    return select(TaskMove.worker_id).where(
        TaskMove.task_id == Task.id,
        TaskMove.kind == "handoff",
        TaskMove.work_round == Task.work_round,
        TaskMove.into_state_id == Task.state_id,
    )


# The classes whose moves are work a worker may author (``caller.is_model``).
_MODEL_CLASSES = (caller_svc.CallerClass.agent.value, caller_svc.CallerClass.mediated.value)


# The rounds, per task, that only a person may close (migration 0075): a
# view, so not a mapped model.
_ROUNDS_NEEDING_PERSON = table(
    "task_rounds_needing_person", column("task_id"), column("work_round")
)


def round_needs_person() -> ColumnElement[bool]:
    """Whether only a person may close the task's current round, as a clause
    correlated on ``Task``: a model whose principal nobody could name moved
    it out of a state that was not a checking station in this round, with no
    worker. Its work is nobody's the server can tell apart, so no model can
    be shown not to be its author. Read by the close
    (:func:`assert_may_close`, ``task.close_needs_person``), by the queue
    (:func:`pull`), by the escalation that tells the person
    (``escalations.waiting_for_a_person``), by the trigger that keeps a
    model from deleting or archiving such a task (migration 0062) and by
    the record of a check
    (``verifications.round_authors``)."""
    # One definition, in the database: the view ``task_rounds_needing_person``
    # (migration 0075), which the trigger on ``tasks`` reads too, through
    # ``task_round_needs_person``. So the queue, the close and the refusal to
    # hide such a round cannot disagree about which round it is. Joined here
    # rather than called through that function: a function the planner does
    # not inline is evaluated task by task, and listing what waits for a
    # person scanned the whole workspace that way (about 490 ms at 20,000
    # tasks, task c3e6584f). As a correlated EXISTS the planner turns it
    # into a semi-join that reads only the moves of a partial index.
    return exists().where(
        _ROUNDS_NEEDING_PERSON.c.task_id == Task.id,
        _ROUNDS_NEEDING_PERSON.c.work_round == Task.work_round,
    )


def _refuse_evidence(reason: str) -> DomainError:
    return DomainError(MessageCode.TASK_CLOSE_EVIDENCE_INVALID, reason=reason)


async def _close_evidence(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID,
    asked: CloseEvidence,
    is_model: bool,
    duplicate_of: uuid.UUID | None,
    decision_id: uuid.UUID | None,
) -> dict[str, str]:
    """Check what the closer names beyond the check, and return it for the
    record of the move.

    Required of a model only (``is_model``); anything named is checked
    whoever names it, so a person's record of a duplicate is as true as a
    model's. Naming what the state does not ask for is refused rather than
    dropped: a caller that believes it recorded a duplicate must not be told
    it did when nothing was written."""
    if duplicate_of is not None and asked is not CloseEvidence.duplicate_of:
        raise _refuse_evidence("duplicate_of_not_asked")
    if decision_id is not None and asked is not CloseEvidence.person_decision:
        raise _refuse_evidence("decision_not_asked")
    record: dict[str, str] = {}
    if asked is CloseEvidence.duplicate_of:
        if duplicate_of is None:
            if is_model:
                raise ConflictError(MessageCode.TASK_CLOSE_REQUIRES_CHECK, missing="duplicate_of")
            return record
        if duplicate_of == task_id:
            raise _refuse_evidence("duplicate_of_itself")
        # Both rows for this transaction before the original's state is
        # read: two checkers closing A as a duplicate of B and B of A, each
        # reading the other still in its station, closed both (second
        # verification of task b871a510). Taken in the order of their ids,
        # the one order every such pair of closes agrees on, so the second
        # waits for the first rather than the two deadlocking; it then reads
        # the original as the first left it.
        await session.execute(
            select(Task.id)
            .where(Task.id.in_((task_id, duplicate_of)))
            .order_by(Task.id)
            .with_for_update(of=Task)
        )
        found = (
            await session.execute(
                select(WorkflowState.closes_work, WorkflowState.close_evidence)
                .select_from(Task)
                .join(WorkflowState, WorkflowState.id == Task.state_id)
                .where(Task.id == duplicate_of, Task.org_id == org_id, Task.deleted_at.is_(None))
            )
        ).one_or_none()
        if found is None:
            raise _refuse_evidence("duplicate_of_not_found")
        # The original is where the work lives. A task closed as a duplicate,
        # or as a person's decision not to do it, holds none: naming it would
        # leave the work in neither task, and two tasks closed as each
        # other's duplicate is the shape that took (found by the verification
        # of task b871a510). Read from the state's attributes, not its name,
        # as every closing rule is: a closing state that asks only for the
        # check is a done one.
        if found.closes_work and found.close_evidence != CloseEvidence.check:
            raise _refuse_evidence("duplicate_of_closed")
        record["duplicate_of"] = str(duplicate_of)
    elif asked is CloseEvidence.person_decision:
        if decision_id is None:
            if is_model:
                raise ConflictError(
                    MessageCode.TASK_CLOSE_REQUIRES_CHECK, missing="person_decision"
                )
            return record
        # The person's act, not a text naming the task: a decision a person
        # recorded (``person_decisions.decide``), of this workspace, listing
        # this task. Nothing a model can write passes for one (eighth
        # verification of task b871a510).
        dec = await decisions_svc.check_for_close(
            session,
            org_id=org_id,
            task_id=task_id,
            decision_id=decision_id,
            kind=DecisionKind.wontfix,
            refuse=_refuse_evidence,
        )
        record["decision_id"] = str(dec.id)
        record["decided_by_identity_id"] = str(dec.decided_by_identity_id)
    return record


async def assert_may_close(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID,
    into_state_id: uuid.UUID,
    worker_id: uuid.UUID | None,
    duplicate_of: uuid.UUID | None = None,
    decision_id: uuid.UUID | None = None,
) -> dict[str, str | None] | None:
    """Refuse a model declaring done work it authored, or work a person asked
    to check. Returns what the activity row records about the close, or None
    when the caller is a person or the system and named nothing.

    Called by ``tasks.set_state`` when the move enters a ``closes_work``
    state. The Default workflow said it in prose -- a task enters ``done``
    after a check passed, or by the person's explicit decision, and an
    agent does not take that second decision alone -- and nothing applied
    it until this guard (docs/adr/0072, amended by docs/adr/0102).

    A person and the system are not asked for the check: the person's
    decision is the second way in, and the system acts on rules a person
    set. A model (an agent, or a Telegram turn, ``services.caller``) needs
    all of:

    - a live lease on the task held by the worker it names. A check is done
      by a session that took the task; a Telegram turn has no worker, so it
      closes nothing until the person confirms through a channel the model
      does not write (task 04d8b905).
    - the task is in a checking station (``workflow_states.checks_work``):
      what is closed is work passed on for checking, never work in progress.
    - the task's verifier (``tasks.verifier_id``) is not a person. A person
      there asked to check the work themselves, and the model leaves the
      close to them. This is the one place that condition is read.
    - the worker is not an author of the work of this round
      (:func:`round_author`). This replaced "another worker handed it over":
      a task a person moved into the station had no such worker, and no
      agent could close it however it was checked.
    - what the state asks beyond the check (``close_evidence``): the task
      this one duplicates, or a person's written decision not to do it.

    What it does not prove: the same model can open a second worker and
    check its own work. On the agent side this is hygiene, not evidence of
    independence.
    """
    caller = await caller_svc.current(session)
    asked = CloseEvidence(
        (
            await session.execute(
                select(WorkflowState.close_evidence).where(WorkflowState.id == into_state_id)
            )
        ).scalar_one()
    )
    if not caller.is_model:
        named = await _close_evidence(
            session,
            org_id=org_id,
            task_id=task_id,
            asked=asked,
            is_model=False,
            duplicate_of=duplicate_of,
            decision_id=decision_id,
        )
        return dict(named) if named else None
    lease = await live_lease(session, task_id=task_id)
    if (
        worker_id is None
        or lease is None
        or not lease.is_live(await _now(session))
        or lease.holder_worker_id != worker_id
    ):
        raise ConflictError(MessageCode.TASK_CLOSE_REQUIRES_CHECK, missing="lease")
    row = (
        await session.execute(
            select(
                WorkflowState.checks_work,
                Identity.kind,
                handed_over_into_station()
                .order_by(TaskMove.moved_at.desc(), TaskMove.id)
                .limit(1)
                .scalar_subquery(),
                Task.work_round,
                round_author(worker_id),
                round_needs_person(),
            )
            .select_from(Task)
            .join(WorkflowState, WorkflowState.id == Task.state_id)
            .outerjoin(Identity, Identity.id == Task.verifier_id)
            .where(Task.id == task_id)
        )
    ).one()
    at_station, verifier_kind, handed_over_by, work_round, is_author, needs_person = row
    # Which state checks is the workflow's to say (``checks_work``), never a
    # name. Closing from anywhere else is closing work nobody passed on for a
    # check.
    if not at_station:
        raise ConflictError(MessageCode.TASK_CLOSE_REQUIRES_CHECK, missing="check_station")
    if verifier_kind == IdentityKind.user:
        raise ConflictError(MessageCode.TASK_CLOSE_VERIFIER_IS_PERSON)
    if needs_person:
        raise ConflictError(MessageCode.TASK_CLOSE_NEEDS_PERSON)
    if is_author:
        raise ConflictError(MessageCode.LEASE_SELF_VERIFICATION)
    named = await _close_evidence(
        session,
        org_id=org_id,
        task_id=task_id,
        asked=asked,
        is_model=True,
        duplicate_of=duplicate_of,
        decision_id=decision_id,
    )
    return {
        "checked_by_worker": str(worker_id),
        "handed_over_by_worker": str(handed_over_by) if handed_over_by else None,
        "work_round": str(work_round),
        **named,
    }


async def release_on_transition(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    new_state_id: uuid.UUID,
    ends_work: bool,
    worker_id: uuid.UUID | None = None,
    cost_tokens: int | None = None,
    cost_credits: Decimal | None = None,
) -> tuple[LeaseRelease, TaskLease] | None:
    """A lease is held for the duration of ONE state; leaving it ends the
    possession. Returns why it ended and the lease, or None when nothing was
    held.

    This is where "moved it on and kept working" stops being a matter of
    discipline. The rule is stated without naming a state, which is not
    tidiness: the workflow is configuration, a project can override it,
    and ``tasks.set_state`` already refuses to hardcode a state name for
    the same reason. Whatever the stations are called, holding one does
    not carry into the next.

    ``done`` and ``handoff`` are told apart because a reader asking what
    a worker handed off for checking must not be answered with work the
    worker finished. ``ends_work`` is a terminal state or one that declares
    the work done (``closes_work``), which a workflow may leave non-terminal:
    the checker that closes into it has handed nothing on.

    Both are what the HOLDER did, so they are recorded only when the holder
    is the one moving the task. A move by somebody else (the owner taking
    the task back, or anyone moving it off a lease whose deadline passed)
    ends the possession as ``preempted`` or ``expired``. Recording it as the
    holder's handoff put words in its mouth, and ``assert_may_close`` reads
    those words: the holder could never check that task again, and any
    other worker could close it as if the dead session had passed it on.

    ``cost_tokens`` and ``cost_credits`` are what the holder reports the
    possession cost it (migration 0061), written on the lease only when the
    holder is the one moving: a cost reported on somebody else's possession,
    or on none, is refused rather than written on theirs or dropped.
    """
    reported = cost_tokens is not None or cost_credits is not None
    lease = await live_lease(session, task_id=task_id)
    if lease is None or lease.state_id == new_state_id:
        if reported:
            raise DomainError(
                MessageCode.TASK_CHECK_REPORT_INVALID, reason="cost_without_possession"
            )
        return None
    holder = await resolve_holder(session, org_id=org_id, actor_id=actor_id, worker_id=worker_id)
    if holder.holds(lease):
        reason = LeaseRelease.done if ends_work else LeaseRelease.handoff
    elif reported:
        raise DomainError(MessageCode.TASK_CHECK_REPORT_INVALID, reason="cost_without_possession")
    elif lease.is_live(await _now(session)):
        reason = LeaseRelease.preempted
    else:
        reason = LeaseRelease.expired
    await release(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        reason=reason,
        require_holder=False,
    )
    if reported:
        lease.cost_tokens = cost_tokens
        lease.cost_credits = cost_credits
        await session.flush()
    # The release wrote ``released_at`` with a statement, not through this
    # object, and the caller reads it.
    await session.refresh(lease)
    return reason, lease


def idle_since(lease: TaskLease) -> dt.datetime | None:
    """``TaskLease.idle_since`` with the configured threshold, for the
    projections every surface lists a lease through.

    Read on this process's clock, not the database's: the projections are
    synchronous, and a sign measured in an hour does not move with the skew
    between the two. The deadlines that decide anything are read on the
    database's clock (``_now``).
    """
    after = dt.timedelta(seconds=get_settings().task_lease_idle_seconds)
    return lease.idle_since(dt.datetime.now(dt.UTC), after)


async def labels_for(session: AsyncSession, leases: Sequence[TaskLease]) -> dict[uuid.UUID, str]:
    """Holder names for a page of leases, in two queries whatever the page.

    The projections need them and cannot each go and look: a list of
    twenty leases resolved one at a time is twenty round trips for a
    column, which is how a read that exists to be cheap stops being
    cheap. It said that and then did it anyway -- a call to ``held_by``
    per row -- which nobody noticed while the only caller was one task's
    history. A board asks for every live possession at once, so the
    figure went from twenty to as many as there are sessions, twice.

    Same resolution as ``held_by``, deliberately: a person must see one
    name for one holder wherever they meet it, in a refusal or in a list.
    """
    worker_ids = {x.holder_worker_id for x in leases if x.holder_worker_id is not None}
    user_ids = {x.holder_user_id for x in leases if x.holder_worker_id is None}
    workers: dict[uuid.UUID, str | None] = {}
    users: dict[uuid.UUID, str | None] = {}
    if worker_ids:
        workers = {
            wid: label
            for wid, label in (
                await session.execute(
                    select(AgentWorker.id, AgentWorker.label).where(AgentWorker.id.in_(worker_ids))
                )
            ).all()
        }
    if user_ids:
        users = {
            uid: handle
            for uid, handle in (
                await session.execute(select(User.id, User.handle).where(User.id.in_(user_ids)))
            ).all()
        }
    out: dict[uuid.UUID, str] = {}
    for x in leases:
        if x.holder_worker_id is not None:
            out[x.id] = workers.get(x.holder_worker_id) or str(x.holder_worker_id)
        else:
            uid = x.holder_user_id
            out[x.id] = (users.get(uid) or str(uid)) if uid is not None else _HOLDER_GONE
    return out


async def last_handoffs(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    limit: int = 500,
) -> Sequence[TaskLease]:
    """The most recent HANDOFF per task: who passed this one on.

    The board's other question, and it is not the same as who holds it.
    A card nobody holds is a card somebody may pick up, and the one fact
    that decides whether they should is who did the work before it
    arrived here -- the checking station's rule is that the check is done
    by somebody other than whoever did it.

    ``handoff`` and not every release: ``done`` is work finished and
    ``expired`` is a session that died, and neither answers "who passed
    this to me". That distinction is why the reason column exists.

    One row per task, chosen by the datastore (``DISTINCT ON``) rather
    than by reading the history and filtering it here: the history grows
    without bound and per task only its head is ever wanted.
    """
    stmt = (
        select(TaskLease)
        .where(
            TaskLease.org_id == org_id,
            TaskLease.released_at.is_not(None),
            TaskLease.release_reason == LeaseRelease.handoff.value,
        )
        .distinct(TaskLease.task_id)
        .order_by(TaskLease.task_id, TaskLease.released_at.desc())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


async def list_leases(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID | None = None,
    worker_id: uuid.UUID | None = None,
    include_released: bool = False,
    since: dt.datetime | None = None,
    after: tuple[dt.datetime, uuid.UUID] | None = None,
    limit: int = 50,
) -> Sequence[TaskLease]:
    """Who holds what, and since when. ``since`` keeps the possessions taken
    from that instant on, so a reading of the history covers a window
    rather than the whole retention.

    Not optional furniture: a possession nobody can see is an invisible
    lock, which is worse than no lock, because the agent that cannot
    proceed also cannot say why.

    Two collections behind one signature, and only one of them is
    bounded. Live possessions are bounded by the sessions running, so a
    page covers them; with ``include_released`` this is the HISTORY, one
    row per acquisition for as long as the retention keeps it, and a
    limit alone would drop the oldest rows in silence. Hence ``after``:
    the keyset is ``(acquired_at, id)``, the order's own key, and both
    columns are NOT NULL so the predicate is exact -- no page repeats a
    row and none skips one.
    """
    stmt = select(TaskLease).where(TaskLease.org_id == org_id)
    if task_id is not None:
        stmt = stmt.where(TaskLease.task_id == task_id)
    if worker_id is not None:
        stmt = stmt.where(TaskLease.holder_worker_id == worker_id)
    if not include_released:
        stmt = stmt.where(TaskLease.released_at.is_(None))
    if since is not None:
        stmt = stmt.where(TaskLease.acquired_at >= since)
    if after is not None:
        at, last_id = after
        stmt = stmt.where(
            or_(
                TaskLease.acquired_at < at,
                and_(TaskLease.acquired_at == at, TaskLease.id > last_id),
            )
        )
    stmt = stmt.order_by(TaskLease.acquired_at.desc(), TaskLease.id.asc()).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def sweep_expired(
    session: AsyncSession,
    *,
    limit: int = 200,
    now: dt.datetime | None = None,
) -> list[uuid.UUID]:
    """Reclaim the leases of sessions that died. Returns the task ids.

    The backstop that did not exist: nothing in the worker looked at
    tasks left in a working state by a session that never came back, so
    one crashed agent stranded its task permanently.

    It releases possession and does NOT move the task's state. Where the
    task should go back to is a workflow question with a workflow answer,
    and a sweep guessing it would write a transition nobody chose. An
    unheld task in a working state is visible, pullable by anybody, and
    honest about what happened; a task the sweep marched backwards is
    none of those.

    Every release it makes is written to the activity log, like every other
    release (ADR-0063): it is the one nobody asked for, so it is the one a
    person most needs to find afterwards. No actor, because nobody acted;
    the session's ``system`` kind says who did. The row names the worker
    that stopped answering and the deadline it missed.
    """
    at = now or await _now(session)
    rows = (
        await session.execute(
            select(
                TaskLease.id,
                TaskLease.task_id,
                TaskLease.org_id,
                TaskLease.holder_worker_id,
                TaskLease.expires_at,
            )
            .where(TaskLease.released_at.is_(None), TaskLease.expires_at <= at)
            .order_by(TaskLease.expires_at.asc())
            .limit(limit)
        )
    ).all()
    if not rows:
        return []
    released = await _end_leases(
        session,
        lease_ids=[r.id for r in rows],
        reason=LeaseRelease.expired,
        expired_by=at,
    )
    await session.flush()
    for r in rows:
        if r.id not in released:
            continue  # released or renewed by its holder between the read and the write
        await _log_expiry(
            session,
            org_id=r.org_id,
            lease_id=r.id,
            task_id=r.task_id,
            holder_worker_id=r.holder_worker_id,
            expires_at=r.expires_at,
        )
        # A possession that ended is counted against the task's budget,
        # whoever ended it; nobody renewing it does not exempt it.
        await escalations_svc.after_spend(
            session,
            org_id=r.org_id,
            actor_id=None,
            task_id=r.task_id,
            # The sweep holds no worker: the escalation names the holder.
            on_behalf_of=r.holder_worker_id,
        )
    return [r.task_id for r in rows if r.id in released]
