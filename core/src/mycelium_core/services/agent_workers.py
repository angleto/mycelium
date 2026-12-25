"""Open a working session, find the ones you left behind, close them.

The model module carries the argument for why this exists at all. The
short version: one authorization yields one credential for every session
on a machine, the MCP transport is stateless on purpose so there is no
session id either, and a name the client invents can collide by accident
with nothing to notice. So the server mints the id.

Three calls, and the shape of each is decided by a failure it prevents.

:func:`open_worker` takes an ``operation_id`` because a session whose
reply was lost to a timeout would otherwise retry and end up with two
workers, holding leases under the first and renewing under the second.

:func:`list_workers` exists because a resumed session has to be able to
find what it was. Without it, a session that lost its context also lost
every lease it held, and nothing short of the deadline would free them.

:func:`close_worker` releases everything the worker still holds, and
that is the point of having it. A session being shut down is the case
where the system KNOWS the work has stopped, and making it wait out a
deadline it does not need is holding a lock for no reason. The two
recovery paths are deliberately different in cost and identical in
outcome: a session that is stopped frees its tasks now, a session that
dies frees them when its lease expires and the sweep reclaims. Neither
needs a person.

:func:`close_idle` is the same argument for the worker itself. A session
that dies never calls :func:`close_worker`, so without it the worker stays
open forever and the sessions panel counts the dead as working.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from agent_harness_adapters.vocabulary import HostCapability
from mycelium_core import db
from mycelium_core.errors import ConflictError, ForbiddenError, NotFoundError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_session import (
    UNKNOWN_SERVICE,
    AgentSession,
    SessionReporter,
    hash_join_key,
    missing_capabilities,
)
from mycelium_core.models.agent_token import AgentToken
from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.models.identity import Identity
from mycelium_core.models.membership import Role
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.services import audit
from mycelium_core.services import caller as caller_svc
from mycelium_core.services.rbac import require_role

#: Postgres ``deadlock_detected``.
_DEADLOCK_SQLSTATE = "40P01"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


async def assistant_identity(
    session: AsyncSession, *, org_id: uuid.UUID, token_id: uuid.UUID | None
) -> uuid.UUID | None:
    """The identity of the assistant a token is bound to, or None.

    None for no token, and for a token bound to no assistant: a bare token
    (the CLI's), a legacy one. Those are not an assistant's sessions, and
    standing in the user's identity for them is what let every such
    credential of one person name every other one's worker.
    """
    if token_id is None:
        return None
    return (
        await session.execute(
            select(Identity.id)
            .select_from(AgentToken)
            .join(Identity, Identity.ai_assistant_id == AgentToken.assistant_id)
            .where(AgentToken.id == token_id, Identity.org_id == org_id)
        )
    ).scalar_one_or_none()


async def caller_identity(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    token_id: uuid.UUID | None,
) -> uuid.UUID | None:
    """The identity behind the calling credential, as provenance: the
    assistant's when the token is bound to one, else the user's own.

    This is what a worker records as who opened it and what a lease records
    as its holder's identity. It is NOT the binding a later call is checked
    against: several credentials share the user's identity, and
    :func:`belongs_to` tells them apart by the token.
    """
    identity_id = await assistant_identity(session, org_id=org_id, token_id=token_id)
    if identity_id is None:
        identity_id = (
            await session.execute(
                select(Identity.id).where(Identity.user_id == actor_id, Identity.org_id == org_id)
            )
        ).scalar_one_or_none()
    return identity_id


def belongs_to(
    worker: AgentWorker,
    *,
    actor_id: uuid.UUID,
    assistant_identity_id: uuid.UUID | None,
    token_id: uuid.UUID | None,
    is_model: bool,
) -> bool:
    """Was this worker opened by the credential asking to act under it?

    A worker id is visible to every member (``list_workers``), and the
    close check records it as the session that checked the work. Accepting
    any id in the workspace let one credential name another's worker and be
    recorded as it, which made that record forgeable.

    The key is the finest one that survives what a session legitimately
    goes through:

    - an assistant's token: the assistant's identity. Its secret is rotated
      under a running session, and the session's worker must survive that.
      Naming a sibling session's worker is still possible, and that is the
      limit ADR-0072 states: one model can open two workers.
    - any other token (the CLI's, a legacy one): the token itself. Those
      credentials have no identity of their own, only the user's, which
      every other credential of that person shares.
    - no token, a person's own session: only a worker that no token opened
      either.
    - no token, a model (a Telegram turn, a dispatched run): none. Such a
      caller has no credential of its own to be told apart by: it would
      share the person's workers, and two runs would share each other's.
      ``open_worker`` refuses it one for the same reason; the server mints
      it one for the execution instead (:func:`mint_hosted`).
    - a worker the server minted for an execution it hosts: nobody. It is
      bound to that run or turn, which the server arms itself
      (:func:`mint_hosted`); naming it from any door is refused, the
      person's included, so it is never one of the person's workers though
      it carries no token.

    A worker opened before the identity was recorded carries none, and is
    matched on its token.
    """
    if worker.opened_by_user_id != actor_id or worker.hosted_kind is not None:
        return False
    if assistant_identity_id is not None and worker.opened_by_identity_id is not None:
        return worker.opened_by_identity_id == assistant_identity_id
    if token_id is not None:
        return worker.opened_by_token_id == token_id
    return not is_model and worker.opened_by_token_id is None


async def open_worker(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    label: str | None = None,
    operation_id: str | None = None,
    token_id: uuid.UUID | None = None,
    join_key: str | None = None,
    model: str | None = None,
    provider: str | None = None,
) -> AgentWorker:
    """Mint a worker for the calling session and return it.

    ``model`` and ``provider`` are what the session says it runs on
    (migration 0061), recorded so that the checks it makes can be counted
    per model (``services.verifications``). Declared, not proven, and kept
    as written when the worker is opened: a retry with the same
    ``operation_id`` never writes them, not even where the first attempt
    named none. A worker that checked work without a model and named one
    afterwards would move checks already recorded into that model's rate
    (second verification of task 17559804).

    ``join_key`` is the key an agent host's session was opened with
    (docs/adr/0078); presented, the worker joins that session, which is how
    the page shows what a session holds. The key proves the caller was
    given it, and only that session was; it must also come from the person
    who opened the session, so a key that leaked to another member joins
    nothing. A key that is unknown, or whose session closed, is refused and
    no worker is opened: the agent's context is stale, and it should learn
    that rather than be handed a worker that belongs nowhere. Membership is
    never authority: the worker is bound to its own credential exactly as
    without a key.

    Member-level, and deliberately no higher. Opening a worker grants
    nothing: the row carries no permission, is never read as authority,
    and a caller with one can do exactly what the same caller could do
    without one. Gating it above the level at which work is done would
    make the identity harder to obtain than the actions it labels.

    Retrying with the same ``operation_id`` returns the existing row
    rather than a second worker. The uniqueness is per credential, not
    global: two different credentials may use the same key and mean
    different sessions.

    Who opened it is read from the session, not taken from the caller:
    it is what :func:`belongs_to` compares every later use with, and a
    provenance the caller supplies is one it can choose.
    """
    await require_role(session, org_id, actor_id, Role.member)
    caller = await caller_svc.current(session)
    if token_id is None:
        token_id = caller.token_id
    if caller.is_model and token_id is None:
        # A model with no token of its own: the worker would carry no
        # credential, and :func:`belongs_to` would hand it to the person.
        raise ForbiddenError(MessageCode.WORKER_NEEDS_CREDENTIAL)
    identity_id = await caller_identity(
        session, org_id=org_id, actor_id=actor_id, token_id=token_id
    )
    session_id: uuid.UUID | None = None
    if join_key is not None and join_key.strip():
        session_id = (
            await session.execute(
                select(AgentSession.id).where(
                    AgentSession.org_id == org_id,
                    AgentSession.join_key_hash == hash_join_key(join_key),
                    AgentSession.opened_by_user_id == actor_id,
                    AgentSession.closed_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if session_id is None:
            raise NotFoundError(MessageCode.SESSION_JOIN_KEY_UNKNOWN)
    if operation_id and token_id is not None:
        existing = (
            await session.execute(
                select(AgentWorker).where(
                    AgentWorker.opened_by_token_id == token_id,
                    AgentWorker.operation_id == operation_id,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            # A retry that now carries the key its first attempt lacked
            # joins; one that carries none leaves the membership as it was.
            changed = False
            if session_id is not None and existing.session_id != session_id:
                existing.session_id = session_id
                changed = True
            if changed:
                existing.version += 1
                await session.flush()
            return existing
    worker = AgentWorker(
        org_id=org_id,
        opened_by_user_id=actor_id,
        opened_by_identity_id=identity_id,
        opened_by_token_id=token_id,
        label=(label[:128] if label else None),
        operation_id=(operation_id[:128] if operation_id else None),
        session_id=session_id,
        model=_declared(model, 128),
        provider=_declared(provider, 64),
        opened_at=_now(),
        last_seen_at=_now(),
    )
    session.add(worker)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="agent_worker",
        entity_id=worker.id,
        action="open",
        diff={
            "label": worker.label or "",
            "session": str(session_id or ""),
            "model": worker.model or "",
            "provider": worker.provider or "",
        },
    )
    return worker


HOSTED_RUN = "agent_run"
HOSTED_TELEGRAM_TURN = "telegram_turn"


async def mint_hosted(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    kind: str,
    key: str,
    identity_id: uuid.UUID | None = None,
    model: str | None = None,
    provider: str | None = None,
) -> AgentWorker:
    """Mint the worker of an execution the server hosts, and make it the
    worker of the rest of this transaction.

    A dispatched run and a Telegram turn are a model's work with no
    credential of its own: no client opens them a worker
    (:func:`open_worker` refuses), and one opened on the person's session
    would be the person's. The server is their host, so it mints one per
    execution, bound to it (``hosted_kind``, ``hosted_key``) and to no
    credential, and arms it here: every write of the execution is stamped
    with it (docs/adr/0115) and none of them is refused for lacking one.
    No caller can name it afterwards (:func:`belongs_to`).

    ``model`` and ``provider`` are what the server knows of the execution,
    not a declaration."""
    worker = AgentWorker(
        org_id=org_id,
        opened_by_user_id=actor_id,
        opened_by_identity_id=identity_id,
        opened_by_token_id=None,
        label=f"{kind}:{key}"[:128],
        hosted_kind=kind,
        hosted_key=key[:128],
        model=_declared(model, 128),
        provider=_declared(provider, 64),
        opened_at=_now(),
        last_seen_at=_now(),
    )
    session.add(worker)
    await session.flush()
    await db.arm_worker(session, worker.id)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="agent_worker",
        entity_id=worker.id,
        action="open",
        diff={
            "label": worker.label or "",
            "hosted": kind,
            "model": worker.model or "",
            "provider": worker.provider or "",
        },
    )
    return worker


def _declared(value: str | None, limit: int) -> str | None:
    """A declared model or provider name as stored: trimmed, cut to the
    column, and None when there is nothing left."""
    if value is None:
        return None
    value = value.strip()[:limit]
    return value or None


async def get_worker(
    session: AsyncSession, *, org_id: uuid.UUID, worker_id: uuid.UUID
) -> AgentWorker:
    worker = (
        await session.execute(
            select(AgentWorker).where(AgentWorker.id == worker_id, AgentWorker.org_id == org_id)
        )
    ).scalar_one_or_none()
    if worker is None:
        raise NotFoundError(MessageCode.WORKER_NOT_FOUND)
    return worker


async def hold_open(session: AsyncSession, *, worker_id: uuid.UUID) -> None:
    """Refuse a closed worker, and keep it open until this transaction ends.

    ``FOR SHARE`` on the worker's row: two calls of the same worker hold it
    together and do not wait on each other, while a close, an UPDATE of the
    row, waits for every call that holds it. The two orders both come out
    right. If the close commits first, this SELECT waits on its row lock,
    re-reads the row, finds it closed and matches nothing: refused. If this
    SELECT runs first, the close waits until this transaction ends, and
    whatever it wrote under the worker, a lease included, is committed
    before the close reads what to give back. No write commits under a
    closed worker.

    The check lives in the locking read, not in the read before it, because
    that read can be stale: a caller that read the worker as open while a
    close was committing would otherwise go on to take a lease under it, and
    a lease on a closed worker is one no ``worker_close`` will ever give
    back."""
    held = (
        await session.execute(
            select(AgentWorker.id)
            .where(AgentWorker.id == worker_id, AgentWorker.closed_at.is_(None))
            .with_for_update(read=True)
        )
    ).scalar_one_or_none()
    if held is None:
        raise NotFoundError(MessageCode.WORKER_NOT_FOUND)


async def touch(session: AsyncSession, *, org_id: uuid.UUID, worker_id: uuid.UUID) -> None:
    """Hold the worker open for this transaction (:func:`hold_open`), and
    have it stamped as seen once the transaction has committed, on the same
    connection (``db.note_worker_seen``)."""
    await hold_open(session, worker_id=worker_id)
    db.note_worker_seen(session, org_id=org_id, worker_id=worker_id)


async def admit(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    worker_id: uuid.UUID,
    caller: caller_svc.Caller,
    delegated_by_token_id: uuid.UUID | None = None,
) -> None:
    """Refuse a worker this caller may not act under, and stamp it otherwise.

    The one rule for acting as a worker, asked by every door that accepts
    one (``tenant_session`` through :func:`declare`, and the possession
    verbs through ``task_leases.resolve_holder``): the worker exists in
    this workspace, is open, and was opened by the credential asking
    (:func:`belongs_to`). Another caller's worker is refused as not found,
    the same answer as an id that does not exist, so acting under it would
    neither record this caller as that session nor say that it exists.

    ``delegated_by_token_id`` is for a capability token, which speaks for
    the agent token that minted it: the worker is matched against that
    token, the credential whose session the worker is."""
    token_id = delegated_by_token_id if delegated_by_token_id is not None else caller.token_id
    worker = await get_worker(session, org_id=org_id, worker_id=worker_id)
    if worker.closed_at is not None or not belongs_to(
        worker,
        actor_id=actor_id,
        assistant_identity_id=await assistant_identity(session, org_id=org_id, token_id=token_id),
        token_id=token_id,
        is_model=caller.is_model,
    ):
        raise NotFoundError(MessageCode.WORKER_NOT_FOUND)
    # The locking read, not the read above, is what refuses a worker closed
    # in between (see :func:`hold_open`).
    await touch(session, org_id=org_id, worker_id=worker_id)


async def session_worker(session: AsyncSession) -> uuid.UUID | None:
    """The worker this transaction writes as, once :func:`declare` set it."""
    raw = (
        await session.execute(text("SELECT current_setting('app.current_worker', true)"))
    ).scalar()
    try:
        return uuid.UUID(str(raw)) if raw else None
    except ValueError:
        return None


async def call_worker(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    worker_id: uuid.UUID | None,
) -> uuid.UUID | None:
    """The worker of this call, from the one place that answers it.

    The worker a verb names in its own arguments, declared as the call's
    (:func:`declare`, which refuses a second, different one); else the one
    the call declared already (the MCP argument, the REST header, the worker
    a hosted execution was minted). A verb that read only its argument
    recorded a move under no worker when the call named its worker in the
    header, while the revision of the same move named it (verification of
    task 06283377): two sources for one fact, and they disagreed."""
    if worker_id is None:
        return await session_worker(session)
    await declare(session, org_id=org_id, actor_id=actor_id, worker_id=worker_id)
    return worker_id


async def declare(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    worker_id: uuid.UUID,
    delegated_by_token_id: uuid.UUID | None = None,
) -> None:
    """Make ``worker_id`` the author of every write of this transaction.

    Validated by :func:`admit`, then set in ``app.current_worker``, which the
    database stamps on each revision and activity row (migration 0079,
    docs/adr/0115). A transaction is one session's work: naming a second,
    different worker in it is refused (``worker.mismatch``) rather than
    splitting its writes between two authors, and naming the same one again
    stamps it again and changes nothing else."""
    current = await session_worker(session)
    if current is not None:
        if current != worker_id:
            raise UnprocessableError(MessageCode.WORKER_MISMATCH)
        # Stamped and held by the first declaration of this transaction.
        return
    await admit(
        session,
        org_id=org_id,
        actor_id=actor_id,
        worker_id=worker_id,
        caller=await caller_svc.current(session),
        delegated_by_token_id=delegated_by_token_id,
    )
    await db.arm_worker(session, worker_id)


async def list_workers(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    token_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    include_closed: bool = False,
    limit: int = 50,
    after: tuple[dt.datetime, uuid.UUID] | None = None,
) -> Sequence[AgentWorker]:
    """Open workers, most recent first; ``after`` goes on past the one opened
    then with that id.

    ``token_id`` narrows to the ones opened on one credential, which is
    the question a resumed session asks about itself. Left out, it
    answers the question a human asks about the workspace.

    ``user_id`` is the same question asked where there is no credential
    to key on. A browser session has no token, so narrowing it by one
    would return nothing at all; every worker records who opened it, and
    for a person that is the finest key there is. The two are not the
    same narrowing and must not be described as one: a credential is
    shared by the sessions launched on a machine, and a user by every
    credential they hold.
    """
    stmt = select(AgentWorker).where(AgentWorker.org_id == org_id)
    if token_id is not None:
        stmt = stmt.where(AgentWorker.opened_by_token_id == token_id)
    if user_id is not None:
        stmt = stmt.where(AgentWorker.opened_by_user_id == user_id)
    if not include_closed:
        stmt = stmt.where(AgentWorker.closed_at.is_(None))
    if after is not None:
        opened, last = after
        stmt = stmt.where(
            or_(
                AgentWorker.opened_at < opened,
                and_(AgentWorker.opened_at == opened, AgentWorker.id > last),
            )
        )
    stmt = stmt.order_by(AgentWorker.opened_at.desc(), AgentWorker.id.asc()).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def sessions_for_workers(
    session: AsyncSession, workers: Sequence[AgentWorker]
) -> dict[uuid.UUID, AgentSession]:
    """Load the joined :class:`AgentSession` rows for ``workers`` in one query."""
    ids = list({w.session_id for w in workers if w.session_id is not None})
    if not ids:
        return {}
    rows = (
        (await session.execute(select(AgentSession).where(AgentSession.id.in_(ids))))
        .scalars()
        .all()
    )
    return {row.id: row for row in rows}


@dataclass(frozen=True, slots=True)
class WorkerHost:
    """What a worker's session says of the service it runs on."""

    key: str
    name: str | None
    model: str | None
    missing: list[HostCapability] | None


def worker_host_meta(worker: AgentWorker, agent_session: AgentSession | None) -> WorkerHost:
    """The service, model, and missing capabilities of one worker row.

    Shared by REST ``GET /tasks/workers`` and MCP ``workers_list`` so both
    surfaces derive the same host metadata from one rule."""
    if agent_session is None:
        return WorkerHost(key=UNKNOWN_SERVICE, name=None, model=worker.model, missing=None)
    return WorkerHost(
        key=agent_session.agent,
        name=agent_session.agent_name,
        model=worker.model or agent_session.model,
        missing=missing_capabilities(
            agent_session.capabilities,
            reported_by=SessionReporter(agent_session.reported_by),
            accepts_messages=agent_session.accepts_messages,
        ),
    )


async def close_worker(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    worker_id: uuid.UUID,
) -> tuple[AgentWorker, list[uuid.UUID]]:
    """Mark a session finished and give back everything it holds.

    Returns the worker and the tasks that were freed. Idempotent: a
    second close frees nothing because there is nothing left to free. A
    model is refused while it holds a task it wrote no handoff on
    (:func:`_assert_handoffs`).

    **Releasing is the whole point, not a convenience.** Being shut down
    is the one case where the system KNOWS the work has stopped, and
    making the tasks wait out a deadline nobody needs is holding a lock
    for no reason. It leaves the two recovery paths different in cost and
    identical in outcome: a session that is stopped frees its tasks now, a
    session that dies frees them when the lease expires and the sweep
    reclaims. No person is needed on either.

    The release reason is ``explicit`` rather than ``expired``: the sweep's
    numbers stay a count of sessions that died, and a clean shutdown does
    not pollute it.

    **The worker row is written first, and conditionally.** Every path that
    takes or keeps work under a worker holds its row first (``hold_open``, a
    ``FOR SHARE`` read refused on a closed worker) and only then writes a
    lease. Closing
    used to go the other way, leases and then the worker row, and the two
    orders deadlocked: a renewal holding the worker row and waiting on its
    lease, against a close holding the lease and waiting on the worker row
    (measured 3 runs out of 3). Taking the worker row first puts every path
    in one order, and it also decides the race with an acquire of the same
    worker. If the close's UPDATE wins, the acquire's ``hold_open`` waits on
    it, then finds the worker closed and is refused. If the acquire's
    ``hold_open`` wins, the close waits until the acquire commits its lease, and the
    release that follows reads after that commit, so it gives the new lease
    back too. Either way no lease is left on a closed worker.
    """
    await require_role(session, org_id, actor_id, Role.member)
    worker = await get_worker(session, org_id=org_id, worker_id=worker_id)
    # Closing frees every task the worker holds, so a model may close only
    # its own: another credential's worker is refused as not found, the
    # answer ``resolve_holder`` gives for acting under it. A person closes
    # any worker of the workspace, which is how a stuck session is cleared.
    caller = await caller_svc.current(session)
    if caller.is_model and not belongs_to(
        worker,
        actor_id=actor_id,
        assistant_identity_id=await assistant_identity(
            session, org_id=org_id, token_id=caller.token_id
        ),
        token_id=caller.token_id,
        is_model=True,
    ):
        raise NotFoundError(MessageCode.WORKER_NOT_FOUND)
    if caller.is_model:
        await _assert_handoffs(session, org_id=org_id, worker_id=worker.id)
    freed = await _close_and_release(session, org_id=org_id, actor_id=actor_id, worker=worker)
    return worker, freed


async def _assert_handoffs(
    session: AsyncSession, *, org_id: uuid.UUID, worker_id: uuid.UUID
) -> None:
    """A model closing its own session gives back what it holds, so it has
    written a handoff on each of those tasks, as it has when it gives one
    back by name (``task_leases.release``): without this, closing the worker
    was the way around that rule. Not asked of the closes nobody in the
    session chose: a person's, a hosted execution ending, the idle sweep."""
    from mycelium_core.services import work_handoff as _handoffs

    held = (
        await session.execute(
            select(TaskLease.task_id)
            .where(TaskLease.holder_worker_id == worker_id, TaskLease.released_at.is_(None))
            .order_by(TaskLease.task_id)
        )
    ).scalars()
    for task_id in held.all():
        await _handoffs.assert_written(session, org_id=org_id, task_id=task_id, worker_id=worker_id)


async def close_hosted(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, worker: AgentWorker
) -> None:
    """End the worker of a hosted execution when the execution ends, giving
    back what it holds as :func:`close_worker` does. Asked by the server for
    the worker it minted, so no caller check: no caller can name it."""
    await _close_and_release(session, org_id=org_id, actor_id=actor_id, worker=worker)


async def close_for_person(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    person_id: uuid.UUID,
    worker_ids: list[uuid.UUID],
) -> list[uuid.UUID]:
    """Close these workers and free what they hold, on a person's word that
    their session is over: the close a person asks for from the sessions
    page, carried out once its relay has ended the session's process
    (docs/adr/0079, amendment of 2026-12-08).

    The caller is the relay, whose credential is not the one the agent's
    worker is bound to, so :func:`close_worker` would refuse it, rightly.
    The authority here is the person's, recorded on the request they wrote
    and checked when they wrote it; a person closes any worker of the
    workspace (see :func:`close_worker`), and ``person_id`` is who the
    closes are logged as. Returns the tasks freed."""
    freed: list[uuid.UUID] = []
    for worker_id in worker_ids:
        worker = await get_worker(session, org_id=org_id, worker_id=worker_id)
        freed += await _close_and_release(session, org_id=org_id, actor_id=person_id, worker=worker)
    return freed


async def _close_and_release(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, worker: AgentWorker
) -> list[uuid.UUID]:
    worker_id = worker.id
    # Imported here rather than at module scope: task_leases imports this
    # module for holder resolution, and the cycle is real.
    from mycelium_core.services import task_leases as _leases
    from mycelium_core.services import time_tracking as _time

    at = _now()
    # A call that names the worker it closes (``worker_close`` over MCP, the
    # header over REST) already holds the row ``FOR SHARE`` (``hold_open``),
    # and this UPDATE upgrades that hold. Two such closes of one worker at
    # once each wait for the other's hold: Postgres breaks the cycle by
    # cancelling one of them (measured: ``DeadlockDetectedError``). The
    # cancelled one is refused as a conflict and its transaction ends, which
    # lets the other close; asked again, it reads the outcome.
    try:
        async with session.begin_nested():
            closed_now = (
                await session.execute(
                    update(AgentWorker)
                    .where(AgentWorker.id == worker_id, AgentWorker.closed_at.is_(None))
                    .values(closed_at=at, version=AgentWorker.version + 1)
                    .returning(AgentWorker.id)
                    .execution_options(synchronize_session=False)
                )
            ).scalar_one_or_none()
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != _DEADLOCK_SQLSTATE:
            raise
        raise ConflictError(MessageCode.WORKER_CLOSE_CONCURRENT) from exc
    # A second close still gives back whatever is left: it frees nothing
    # when the first one did its job, and that costs one read.
    freed = await _leases.release_all_for_worker(
        session, org_id=org_id, actor_id=actor_id, worker_id=worker_id
    )
    # Its timer ends now: the close was asked for (docs/adr/0083).
    await _time.end_for_workers(session, worker_ids=[worker_id], actor_id=actor_id, at=at)
    await session.refresh(worker)
    if closed_now is not None:
        await audit.log(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="agent_worker",
            entity_id=worker.id,
            action="close",
            diff={"freed": str(len(freed))},
        )
    return freed


async def close_idle(
    session: AsyncSession,
    *,
    idle_for: dt.timedelta,
    limit: int = 200,
    now: dt.datetime | None = None,
) -> list[uuid.UUID]:
    """Close the workers of sessions that ended without saying so.

    A worker used to close only through :func:`close_worker`, and a session
    that is killed, crashes or runs out of context calls nothing. Measured
    in production on 2026-11-17: 167 workers opened since the feature
    shipped, 10 closed, 157 still open, one of them holding a task. The
    sessions panel counted all 157 as working.

    Closed here: a worker nobody has seen for ``idle_for`` that holds no
    unreleased lease. Both conditions, because each alone is wrong. Silence
    alone would close a session in the middle of a long lease it took with
    a long TTL; holding nothing alone would close a session between two
    tasks. A worker that still holds an expired lease is left for the next
    pass, after the lease sweep has reclaimed it: this function never
    releases anything, so it never competes with the paths that do.

    The decision is one conditional UPDATE, so nothing between a read and
    a write can make it stale, over the workers no call holds: one a call
    holds open (:func:`hold_open`) is skipped, not waited on, since it is
    plainly not idle, and a close re-checked after that call commits would
    not see a lease it took (the re-check reads the leases as of the
    statement's start). A session that was only quiet and comes back is refused with
    ``worker.not_found``, opens a new worker and carries on: it held
    nothing, so it lost nothing.

    Logged as a ``close`` with no actor, like the lease sweep's releases:
    nobody acted, and the ``system`` kind of the session says who did.
    """
    at = now or _now()
    cutoff = at - idle_for
    live_lease = (
        select(TaskLease.id)
        .where(
            TaskLease.holder_worker_id == AgentWorker.id,
            TaskLease.released_at.is_(None),
        )
        .exists()
    )
    idle = and_(
        AgentWorker.closed_at.is_(None),
        func.coalesce(AgentWorker.last_seen_at, AgentWorker.opened_at) < cutoff,
        ~live_lease,
    )
    candidates = (
        select(AgentWorker.id)
        .where(idle)
        .order_by(func.coalesce(AgentWorker.last_seen_at, AgentWorker.opened_at).asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    # The predicate is repeated on the UPDATE itself: the candidates were
    # chosen on a snapshot, and only the UPDATE's own WHERE is re-checked
    # against a row a concurrent stamp changed under it.
    closed = (
        await session.execute(
            update(AgentWorker)
            .where(AgentWorker.id.in_(candidates), idle)
            .values(closed_at=at, version=AgentWorker.version + 1)
            .returning(AgentWorker.id, AgentWorker.org_id, AgentWorker.last_seen_at)
            .execution_options(synchronize_session=False)
        )
    ).all()
    for row in closed:
        await audit.log(
            session,
            org_id=row.org_id,
            actor_id=None,
            entity="agent_worker",
            entity_id=row.id,
            action="close",
            diff={
                "reason": "idle",
                "last_seen_at": row.last_seen_at.isoformat() if row.last_seen_at else "",
                "freed": "0",
            },
        )
    from mycelium_core.services import time_tracking as _time

    # Nobody asked for this close: the timers end at the agent's last sign
    # of life, not now (docs/adr/0083).
    await _time.end_for_workers(
        session, worker_ids=[row.id for row in closed], actor_id=None, at=None
    )
    return [row.id for row in closed]
