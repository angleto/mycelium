"""Database access and tenant context for RLS.

Multi-tenant isolation is a primary defense (docs/adr/0002, 0015):
every application transaction sets session GUCs that the RLS policies
read via ``current_setting(...)``. Queries cannot see another
workspace's data even if they forget the predicate.

GUCs used:
- ``app.current_org``     uuid of the current organization
- ``app.current_user``    uuid of the authenticated user
- ``app.current_project`` uuid of the current project (memory), optional

Caller GUCs, read by the audit writers and the database's guards:
- ``app.current_actor_kind`` / ``app.current_actor_subject`` the credential
- ``app.current_worker`` the working session the caller named, once
  validated as open and its own (docs/adr/0115); every revision and activity
  row is stamped with it by the database (migration 0079)
- ``app.task_write_needs_worker`` ``on`` for a model that named no worker
  while ``task_lease_required_for_agents`` is on (one with a credential of
  its own, a dispatched run, a Telegram turn: :func:`_needs_worker`): its
  writes on a task are refused (``task.write.needs_worker``)
- ``app.lease_fence`` the fence of the possession a write is made under,
  when the caller presents one (:func:`arm_lease_fence`): the database
  refuses the write unless the worker holds the task's lease with that
  fence (migration 0098)
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import logging
import random
import ssl
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from sqlalchemy import Connection, event, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session
from sqlalchemy.util import await_only

from mycelium_core.config import get_settings
from mycelium_core.errors import AuthError, ConflictError, ForbiddenError, UnprocessableError
from mycelium_core.i18n import MessageCode

if TYPE_CHECKING:  # import-time cost + no runtime need: typing only
    from sqlalchemy.engine.interfaces import DBAPIConnection, Dialect
    from sqlalchemy.pool import ConnectionPoolEntry

_log = logging.getLogger("mycelium.db")

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


# SQLSTATEs whose meaning is "THIS connection attempt lost the race with the
# network or with a server that is a moment away from being ready" -- i.e.
# transient by construction AND safe to repeat, because nothing happened that
# a second attempt could duplicate. Deliberately a short ALLOW-list: anything
# not listed surfaces on the first attempt.
#
# Excluded on purpose, because these are the tempting ones:
#
# - 53300 too_many_connections and 08004
#   sqlserver_rejected_establishment_of_sqlconnection are ADMISSION decisions:
#   the server (or a pooler in front of it) is at its limit and said so.
#   Retrying multiplies our connect rate against a server that is by
#   definition already saturated, which is the opposite of what helps. The
#   answer to 53300 is the connection budget in ``get_engine``, not a retry.
# - 08P01 protocol_violation is a wire-level disagreement (driver or pooler
#   bug, a mangled stream). It is deterministic: the retry reproduces it.
# - 08007 transaction_resolution_unknown is about a transaction whose outcome
#   is unknown, not about a connection that failed to open. Blind-retrying an
#   unknown-outcome operation is not safe by construction.
# - 28000/28P01 (invalid authorization / password), 3D000 (unknown database)
#   and 42501 (insufficient privilege) are permanent configuration errors;
#   for the auth codes retrying is actively harmful, since repeated failures
#   are what trip account lockout / fail2ban.
_RETRYABLE_CONNECT_SQLSTATES = frozenset(
    {
        "08000",  # connection_exception (class root: generic connection loss)
        "08001",  # sqlclient_unable_to_establish_sqlconnection
        "08003",  # connection_does_not_exist (the server hung up on us)
        "08006",  # connection_failure
        "57P03",  # cannot_connect_now (starting up / in recovery / failover)
    }
)


def _is_transient_connect_error(exc: BaseException) -> bool:
    """True iff ``exc`` is a failure to ESTABLISH a connection that a retry
    can plausibly fix.

    Narrow on purpose. This classifier only ever sees exceptions raised by
    ``dialect.connect()``, so no query error can reach it; what it must still
    exclude is the permanent-configuration family (bad password, wrong
    database, untrusted certificate), which a retry cannot fix.

    - ``OSError`` covers the whole socket/TLS-handshake family:
      ``ConnectionResetError`` (a reset handshake),
      ``ConnectionRefusedError``, ``socket.gaierror`` (transient DNS),
      ``TimeoutError`` and ``ssl.SSLError``. At the connect boundary an
      OSError is by definition a network-level failure.
    - ``ssl.SSLCertVerificationError`` is carved back OUT: it is an OSError
      subclass, but a certificate that does not verify now will not verify
      100 ms later. Surface it immediately instead of hiding it behind three
      identical failures.
    - Driver errors are matched on ``sqlstate`` (asyncpg and psycopg both
      expose it) against the allow-list above, so no driver import is needed
      here and the classifier stays dialect-agnostic.
    """
    if isinstance(exc, ssl.SSLCertVerificationError):
        return False
    if isinstance(exc, OSError):
        return True
    sqlstate = getattr(exc, "sqlstate", None)
    return isinstance(sqlstate, str) and sqlstate in _RETRYABLE_CONNECT_SQLSTATES


def _connect_with_retry(
    dialect: Dialect,
    conn_rec: ConnectionPoolEntry | None,
    cargs: tuple[Any, ...],
    cparams: dict[str, Any],
) -> DBAPIConnection:
    """``do_connect`` hook: retry connection CREATION with bounded backoff.

    SQLAlchemy retries nothing here. When a managed Postgres reached over the
    network resets the socket mid-TLS-handshake, that ``ConnectionResetError``
    propagates out of ``pool._create_connection`` and becomes a 500 on a
    request that never even ran a query. ``pool_pre_ping`` does NOT cover
    this: it validates a REUSED connection before handing it out, so it is a
    no-op on the creation path.

    Scope, stated plainly: this absorbs a SINGLE-EVENT failure -- one dropped
    handshake, a server a moment away from accepting connections again. It is
    not a circuit breaker and not an outage cure. If the server or the network
    path to it is refusing connections, every attempt fails, the bound below
    is exhausted (at worst ``db_connect_max_attempts`` x the per-attempt
    connect timeout) and the original driver exception surfaces unchanged.

    Why ``do_connect`` and not ``async_creator=``: this hook is handed the
    ``cargs``/``cparams`` SQLAlchemy already derived from the URL -- host,
    port, user, password, database, the ``ssl`` option, plus whatever
    ``connect_args`` added (our connect timeout). Delegating to
    ``dialect.connect(*cargs, **cparams)`` reproduces the stock connect
    EXACTLY: there is no DSN to re-parse and no way for a URL option to be
    silently dropped on the retry path. ``async_creator=`` would hand us an
    empty canvas and force us to rebuild the DSN by hand, which is how
    credentials and TLS options get lost.

    Greenlet semantics: ``do_connect`` runs inside SQLAlchemy's greenlet
    bridge (the asyncpg DBAPI adapter itself calls ``await_only`` under us),
    so the backoff sleep MUST be ``await_only(asyncio.sleep(...))`` -- a
    ``time.sleep`` here would block the event loop of every other in-flight
    request, i.e. turn one slow connect into a fleet-wide stall.

    Bounded in total wall clock: at most ``db_connect_max_attempts`` attempts,
    each capped by the asyncpg-level ``db_connect_timeout_seconds``, plus a
    full-jitter exponential backoff off ``db_connect_retry_base_seconds``. A
    request cannot hang here; it fails with the original driver exception.
    """
    settings = get_settings()
    attempts = max(1, settings.db_connect_max_attempts)
    base = max(0.0, settings.db_connect_retry_base_seconds)
    for attempt in range(1, attempts + 1):
        try:
            return dialect.connect(*cargs, **cparams)
        except Exception as exc:
            if attempt >= attempts or not _is_transient_connect_error(exc):
                raise
            # Full jitter (AWS's "exponential backoff and jitter"): when a
            # blip takes out N in-flight connects at the same instant, a
            # deterministic backoff would have all N retry at the same instant
            # too -- a self-inflicted thundering herd on top of the blip.
            jitter_ceiling = base * 2 ** (attempt - 1)
            delay = random.uniform(0.0, jitter_ceiling)  # noqa: S311 (jitter, not crypto)
            _log.warning(
                "db connect attempt %d/%d failed (%s: %s); retrying in %.3fs",
                attempt,
                attempts,
                type(exc).__name__,
                exc,
                delay,
            )
            await_only(asyncio.sleep(delay))
    raise AssertionError("unreachable: the loop above always returns or raises")


def get_engine() -> AsyncEngine:
    """The process-wide async engine, with an EXPLICITLY sized pool.

    Explicit sizing makes this app's connection footprint on a managed
    instance shared with another project a KNOWN number. The ceiling below is
    10 + 5 = 15 per process, the same total SQLAlchemy's implicit defaults
    already gave us (5 + 10) and that production has run on; what changes is
    the SPLIT. Ten of the fifteen are now persistent instead of five, so a
    burst is served from already-open connections rather than from overflow
    connections, which are opened on the request's critical path and then
    discarded on return. Do not shrink the total below the worker's structural
    concurrency (~12 overlapping sweep loops, one session each), or normal
    operation turns into checkout timeouts.

    Connection budget. The premise, to re-derive if any of it changes: the
    instance is a Scaleway Managed Postgres ``db-dev-s`` with
    ``max_connections = 100``, shared with a co-tenant project, and Postgres
    keeps ``superuser_reserved_connections`` (3) aside. THREE processes hold
    one of these pools, one per deployment, each 1 replica x 1 process: the
    backend (uvicorn, no ``--workers`` in docker/backend.Dockerfile, with the
    MCP server mounted into the same app), the worker
    (``python -m mycelium_worker.main``) and sdi-inbound (uvicorn; its handler
    calls ``ingest_notification`` -> ``tenant_session``, so it holds a pool
    like the others).

        per-process ceiling   = pool_size + max_overflow = 10 + 5 = 15
        steady-state ceiling  = 3 pools x 15             =         45
        rolling-update ceiling= 6 pools x 15             =         90

    Those two totals are WORST CASES, not expectations: a QueuePool opens
    connections on demand and only reaches its ceiling under sustained
    concurrency, which the backend (single-digit requests per minute) and
    sdi-inbound (event-driven) never approach. The number to watch is the
    worker's, since it is the one with a dozen concurrent loops. The
    rolling-update line assumes every pool of both the old and the new pod
    saturated at the same instant, which is why it is a bound and not a plan:
    if it ever becomes real, lower MYCELIUM_DB_POOL_SIZE for the roll rather
    than discovering it as 53300.

    The invariant to preserve when scaling out: summed over the deployments,
    ``replicas x processes_per_replica x (pool_size + max_overflow) x 2`` must
    stay under ``max_connections - reserved - co-tenant share``. Adding a
    replica or a uvicorn ``--workers`` value WITHOUT lowering
    MYCELIUM_DB_POOL_SIZE breaks it, and the failure mode is 53300
    too_many_connections for everyone on the instance, us and the co-tenant
    alike. The knobs are per-deployment env vars: the worker and sdi-inbound
    do not need the backend's ceiling, so trimming theirs is the first lever
    when the instance gets tight.

    What this does and does not address. Sizing bounds the footprint and lets
    a burst be served by connections that are already open; the ``do_connect``
    retry absorbs a single-event connect failure; ``pool_pre_ping`` heals a
    connection killed while idle, one checkout at a time, which is also why
    there is no age-based ``pool_recycle`` window by default (see config.py).
    NONE of that is a defence against a database that stops admitting new
    connections at all -- a firewall/ACL change, a hard outage: every attempt
    then fails, the retry exhausts its bound, and the error surfaces. That
    failure mode is diagnosed on the server side, not survived here.
    """
    global _engine
    if _engine is None:
        settings = get_settings()
        _engine = create_async_engine(
            settings.database_url,
            pool_pre_ping=True,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_timeout=settings.db_pool_timeout_seconds,
            # -1 (never) by default: pool connections tend to be opened
            # together, so their ages are correlated and an age window expires
            # the whole pool at once. config.py has the full argument.
            pool_recycle=settings.db_pool_recycle_seconds,
            # LIFO: hand back the most recently used connection, so reuse
            # concentrates on a small hot set instead of round-robining over
            # every connection in the pool. Under light traffic the cold tail
            # is simply not handed out; when it eventually is, pool_pre_ping
            # replaces it if it died meanwhile.
            pool_use_lifo=True,
            # Bounds the handshake itself; asyncpg's own default is 60 s,
            # which is unbounded enough to hang a request. See config.py.
            connect_args={"timeout": settings.db_connect_timeout_seconds},
            future=True,
        )
        # Registered on ``sync_engine``: ``do_connect`` is a DialectEvents hook
        # and AsyncEngine deliberately refuses sync-level event registration.
        event.listen(_engine.sync_engine, "do_connect", _connect_with_retry)
        event.listen(_engine.sync_engine, "handle_error", _refusal_from_trigger)
    return _engine


# What the triggers guarding a task that waits for a person raise
# (migration 0062: ``tasks_waiting_guard``, ``task_tags_waiting_guard``).
_WAITING_SQLSTATE = "MW001"
_WAITING_PREFIX = "task_escalated:"
# The reason ``tasks_waiting_guard`` gives for a task in a checking station
# in a round only a person may close: no escalation, the close's refusal.
_ROUND_NEEDS_PERSON = "round_needs_person"
# What the trigger on ``person_decision_tasks`` raises when the task left
# the round the service read before the decision was written (migration
# 0063): a reopen committed in between.
_DECISION_ROUND_SQLSTATE = "MW002"
# What the trigger on ``capability_tokens`` raises when the authority minting
# a capability is not live at the mint (migration 0117,
# ``capability_tokens_born_usable``): the minting credential is refused as
# it would be at its next authentication.
_MINT_WITHOUT_AUTHORITY_SQLSTATE = "MW003"
# What the triggers on ``tasks`` and ``comments`` raise when a model with a
# credential of its own writes on a task naming no worker (migration 0079).
_NEEDS_WORKER_SQLSTATE = "MW005"
# What the triggers of migration 0098 raise when a model's worker writes on a
# task whose lease it lost (expired or taken back) and has not taken again,
# or presents the fence of a possession that has ended:
# ``task_lease_lost:<holder now>``.
_LEASE_LOST_SQLSTATE = "MW007"
_LEASE_LOST_PREFIX = "task_lease_lost:"
# What the triggers on ``memory_blob_tags`` and ``memory_blobs`` raise when a
# blob would name two projects, or a project tag against its scalar
# (migration 0081): ``memory_project_tag_mismatch:<scalar|none>:<tags>``.
# The partial unique index behind the same rule raises a unique violation
# under its own name when two writes overlap.
_PROJECT_TAG_SQLSTATE = "MW006"
_PROJECT_TAG_PREFIX = "memory_project_tag_mismatch:"
_ONE_PROJECT_INDEX = "uq_memory_blob_tags_one_project"
_UNIQUE_VIOLATION = "23505"
# What ``tasks_start_guard`` raises when a model starts a task a dependency
# holds back (migration 0088): the predecessors follow the prefix.
_HELD_BACK_SQLSTATE = "MW004"
_HELD_BACK_PREFIX = "task_held_back:"
# Same SQLSTATE, the other refusal of migration 0088: a model ending a hold
# on a task that has not started.
_HOLD_RELEASE_PREFIX = "task_hold_release:"
# Same SQLSTATE, migration 0109: a model starting a task while a question to
# its reporter is open.
_AWAITS_REPORTER_PREFIX = "task_awaits_reporter:"


def _refusal_from_trigger(context: Any) -> None:
    """``handle_error`` hook: the database's refusal of a model's write on a
    waiting task becomes the refusal the services give for it
    (``task.escalated``, 409), whatever door reached the database, and its
    refusal of a decision whose task was reopened meanwhile becomes
    ``task.decision_round_changed`` (409), its refusal of a model's write on
    a task with no worker becomes ``task.write.needs_worker`` (403), its
    refusal of a blob in two projects, by trigger or by the unique index,
    becomes ``memory.project_tag_mismatch`` (422), and its refusal of a
    model starting a held-back task becomes ``task.held_back`` (409,
    migration 0088) or, held by a question to its reporter,
    ``task.awaits_reporter`` (409, migration 0109), its refusal of a
    write by a worker that lost the
    task becomes ``task.lease.fence_stale`` (409, migration 0098), and its
    refusal of a capability whose minter is not live becomes
    ``auth.token_invalid`` (401). Raising
    from this hook replaces the driver error; any other error is left as it
    was."""
    seen: BaseException | None = context.original_exception
    while seen is not None:
        if getattr(seen, "sqlstate", None) == _MINT_WITHOUT_AUTHORITY_SQLSTATE:
            raise AuthError(MessageCode.AUTH_TOKEN_INVALID)
        if getattr(seen, "sqlstate", None) == _PROJECT_TAG_SQLSTATE:
            text_ = str(seen)
            parts = (
                text_.split(_PROJECT_TAG_PREFIX, 1)[1].split()[0].split(":", 1)
                if _PROJECT_TAG_PREFIX in text_
                else []
            )
            raise UnprocessableError(
                MessageCode.MEMORY_PROJECT_TAG_MISMATCH,
                project_id=parts[0] if parts else "unknown",
                project_tags=parts[1].replace(",", ", ") if len(parts) > 1 else "unknown",
            )
        if (
            getattr(seen, "sqlstate", None) == _UNIQUE_VIOLATION
            and getattr(seen, "constraint_name", None) == _ONE_PROJECT_INDEX
        ):
            raise UnprocessableError(
                MessageCode.MEMORY_PROJECT_TAG_MISMATCH,
                project_id="unknown",
                project_tags="two, written at the same time",
            )
        if getattr(seen, "sqlstate", None) == _NEEDS_WORKER_SQLSTATE:
            raise ForbiddenError(MessageCode.TASK_WRITE_NEEDS_WORKER)
        if getattr(seen, "sqlstate", None) == _LEASE_LOST_SQLSTATE:
            # The holder's name runs to the end of the message's first line:
            # a worker's label may hold spaces.
            text_ = str(seen)
            holder = (
                text_.split(_LEASE_LOST_PREFIX, 1)[1].splitlines()[0].strip()
                if _LEASE_LOST_PREFIX in text_
                else "unknown"
            )
            raise ConflictError(MessageCode.LEASE_FENCE_STALE, holder=holder)
        if getattr(seen, "sqlstate", None) == _DECISION_ROUND_SQLSTATE:
            raise ConflictError(MessageCode.PERSON_DECISION_ROUND_CHANGED)
        if getattr(seen, "sqlstate", None) == _HELD_BACK_SQLSTATE and (
            _HOLD_RELEASE_PREFIX in str(seen)
        ):
            text_ = str(seen)
            raise ConflictError(
                MessageCode.TASK_HOLD_RELEASE,
                successors=text_.split(_HOLD_RELEASE_PREFIX, 1)[1].split()[0],
            )
        if getattr(seen, "sqlstate", None) == _HELD_BACK_SQLSTATE and (
            _AWAITS_REPORTER_PREFIX in str(seen)
        ):
            raise ConflictError(MessageCode.TASK_AWAITS_REPORTER)
        if getattr(seen, "sqlstate", None) == _HELD_BACK_SQLSTATE:
            text_ = str(seen)
            held = (
                text_.split(_HELD_BACK_PREFIX, 1)[1].split()[0]
                if _HELD_BACK_PREFIX in text_
                else ""
            )
            raise ConflictError(MessageCode.TASK_HELD_BACK, predecessors=held)
        if getattr(seen, "sqlstate", None) == _WAITING_SQLSTATE:
            text_ = str(seen)
            reason = (
                text_.split(_WAITING_PREFIX, 1)[1].split()[0] if _WAITING_PREFIX in text_ else ""
            )
            if reason == _ROUND_NEEDS_PERSON:
                raise ConflictError(MessageCode.TASK_CLOSE_NEEDS_PERSON)
            raise ConflictError(MessageCode.TASK_ESCALATED, reason=reason)
        seen = seen.__cause__


#: ``session.info`` key: the workers a transaction named, by id, with their
#: workspace, to stamp as seen once it has committed (:func:`_stamp_seen`).
WORKERS_SEEN = "workers_seen"
#: How long the stamp of ``last_seen_at`` may wait on a lock that is not a
#: row's (a row lock it skips) before it is dropped.
STAMP_LOCK_TIMEOUT_MS = 200


def note_worker_seen(session: AsyncSession, *, org_id: uuid.UUID, worker_id: uuid.UUID) -> None:
    """Record that this transaction's call came from ``worker_id``: the
    session stamps it as seen after the commit (:func:`_stamp_seen`)."""
    session.info.setdefault(WORKERS_SEEN, {})[worker_id] = org_id


async def _stamp_seen(conn: AsyncConnection, seen: dict[uuid.UUID, uuid.UUID]) -> None:
    """Stamp ``last_seen_at`` on the workers a call named, on the call's own
    connection, in a short transaction after the call's has committed.

    A reading for a human, and what keeps a quiet session from being taken
    for a dead one (``agent_workers.close_idle``). It is never written in the
    call's transaction: an UPDATE there held the worker's row until the call
    ended, and a long call of a worker held every other call of the same
    worker (task 06283377). Nor on a connection of its own: a second
    connection per call waited on a saturated pool and lost the stamp
    exactly under load (``test_escalation_sequences`` in CI, run
    48356406395; reproduced with a pool of one).

    The same sign of life pushes the deadlines of the leases the worker
    holds (:func:`keep_leases_alive`, migration 0098), in a savepoint of the
    same transaction: a lease lives as long as its worker.

    It never waits on a row: one another transaction holds (a live call of
    the same worker, a close) is skipped. Any failure, a lock it waited on
    for :data:`STAMP_LOCK_TIMEOUT_MS` included, is logged and dropped: the
    call has already committed, and what refuses a closed worker is
    ``agent_workers.hold_open``, not this reading. A worker whose every
    stamp was dropped for ``agent_worker_idle_close_seconds`` may be closed
    as idle; so may one quiet for that long between its call's commit and
    this stamp if the call left it holding nothing. Its next call is refused
    as not found and opens a new worker, as any quiet session's does."""
    for worker_id, org_id in seen.items():
        try:
            async with conn.begin():
                await conn.execute(
                    text(
                        "SELECT set_config('app.current_org', :org, true),"
                        "       set_config('lock_timeout', :lt, true)"
                    ),
                    {"org": str(org_id), "lt": f"{STAMP_LOCK_TIMEOUT_MS}ms"},
                )
                await conn.execute(
                    text(
                        "UPDATE agent_workers SET last_seen_at = now() WHERE id = ("
                        "SELECT id FROM agent_workers WHERE id = :w AND closed_at IS NULL "
                        "FOR NO KEY UPDATE SKIP LOCKED)"
                    ),
                    {"w": worker_id},
                )
                # A savepoint, so a failure here costs the push and not the
                # stamp; dropped and logged like it, for the same reason: the
                # call has committed, and the next call pushes again. Not a
                # transaction of its own: a second BEGIN, set_config and
                # COMMIT per call is three more round trips on the
                # connection the call holds.
                try:
                    async with conn.begin_nested():
                        await keep_leases_alive(conn, [worker_id])
                except (SQLAlchemyError, OSError) as exc:
                    _log.warning("worker %s: leases not kept alive (%r)", worker_id, exc)
        except (SQLAlchemyError, OSError) as exc:
            _log.warning("worker %s: last_seen_at not stamped (%r)", worker_id, exc)


#: ``session.info`` key: how many times this transaction served each memory
#: blob to a search, by workspace, to count once it has committed
#: (:func:`_stamp_served`).
BLOBS_SERVED = "blobs_served"


def note_blobs_served(
    session: AsyncSession, *, org_id: uuid.UUID, blob_ids: Iterable[uuid.UUID]
) -> None:
    """Record that this transaction's call returned these blobs: the session
    counts the access after the commit (:func:`_stamp_served`)."""
    session.info.setdefault(BLOBS_SERVED, {}).setdefault(org_id, Counter()).update(blob_ids)


async def _stamp_served(conn: AsyncConnection, served: dict[uuid.UUID, Counter[uuid.UUID]]) -> None:
    """Count the access to the blobs a search returned, on the call's own
    connection, in a short transaction after the call's has committed.

    What the tier decay reads (``memory.recompute_tier``), so, like
    :func:`_stamp_seen`, it is never written in the call's transaction: an
    UPDATE there held the row of every blob returned until the call ended. A
    save that rewrites two blobs of one note then deadlocked with a search
    returning both, and an assistant's turn that searched and then renamed a
    note deadlocked with a person renaming it (task c0fe1545).

    It never waits on a row: one an index write holds is skipped, and that
    access is not counted. Any failure is logged and dropped: the call has
    already committed."""
    for org_id, counts in served.items():
        try:
            async with conn.begin():
                await conn.execute(
                    text(
                        "SELECT set_config('app.current_org', :org, true),"
                        "       set_config('lock_timeout', :lt, true)"
                    ),
                    {"org": str(org_id), "lt": f"{STAMP_LOCK_TIMEOUT_MS}ms"},
                )
                await conn.execute(
                    text(
                        "UPDATE memory_blobs b SET access_count = b.access_count + s.n,"
                        " access_score = b.access_score + s.n, last_accessed_at = now()"
                        " FROM (SELECT m.id, u.n FROM memory_blobs m"
                        " JOIN unnest(CAST(:ids AS uuid[]), CAST(:ns AS int[])) AS u(id, n)"
                        " ON u.id = m.id WHERE m.org_id = CAST(:org AS uuid)"
                        " FOR NO KEY UPDATE OF m SKIP LOCKED) s"
                        " WHERE b.id = s.id AND b.org_id = CAST(:org AS uuid)"
                    ),
                    {
                        "org": str(org_id),
                        "ids": [str(b) for b in counts],
                        "ns": list(counts.values()),
                    },
                )
        except (SQLAlchemyError, OSError) as exc:
            _log.warning("%d memory blobs: access not counted (%r)", len(counts), exc)


async def _after_commit(session: AsyncSession, conn: AsyncConnection) -> None:
    """What a transaction leaves to do once it has committed."""
    seen = session.info.pop(WORKERS_SEEN, None)
    if seen:
        await _stamp_seen(conn, seen)
    served = session.info.pop(BLOBS_SERVED, None)
    if served:
        await _stamp_served(conn, served)


async def keep_leases_alive(
    conn: AsyncConnection | AsyncSession, worker_ids: list[uuid.UUID]
) -> None:
    """Push the deadline of every lease ``worker_ids`` hold: a sign of life
    of the worker is a sign of life of its possessions (migration 0098,
    ``task_leases_keep_alive``, which says how far and where not). Called
    by the stamp of a worker's call (:func:`_stamp_seen`) and by a session's
    hook (``agent_sessions.report``). Rows another transaction holds are
    skipped, never waited on."""
    if not worker_ids:
        return
    await conn.execute(
        text("SELECT task_leases_keep_alive(CAST(:ws AS uuid[]), :ttl)"),
        {"ws": [str(w) for w in worker_ids], "ttl": get_settings().task_lease_ttl_seconds},
    )


@asynccontextmanager
async def _session_on_one_connection() -> AsyncIterator[tuple[AsyncSession, AsyncConnection]]:
    """A session bound to one connection for its whole life, so the work
    after its commit (:func:`_stamp_seen`) runs on the connection the call
    already holds, never a second one."""
    async with get_engine().connect() as conn:
        async with AsyncSession(bind=conn, expire_on_commit=False, autoflush=False) as session:
            yield session, conn


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    global _sessionmaker
    if _sessionmaker is None:
        _sessionmaker = async_sessionmaker(
            bind=get_engine(),
            expire_on_commit=False,
            autoflush=False,
        )
    return _sessionmaker


# Closed set of actor kinds; mirrored at the DB level by the
# ``ck_activity_log_actor_kind`` and ``entity_revision`` CHECK constraints
# (baseline 0001; ``ingest_connector`` added by migration 0045,
# ``human_stdio`` by 0074, no longer opened since stdio authenticates with an
# agent token, and kept for the rows written before). Kept as a plain string
# rather than an Enum so it stays a string at the GUC boundary: human_direct, human_api,
# human_telegram, human_stdio, agent_run, mcp_token, system, issuer_api_key,
# payment_connector, ingest_connector.
ActorKind = str


@asynccontextmanager
async def index_maintenance_scope(session: AsyncSession) -> AsyncIterator[None]:
    """Run search-index maintenance without the caller's PROJECT perimeter.

    ``p_memory_blobs`` carries a project term that ``p_blob_sources``,
    ``p_notes``, ``p_note_part`` and ``p_tasks`` do not (baseline 0001), so
    a request that arms ``app.current_project`` can read and write the
    source row while the blob derived from it is invisible. The index is
    not in the caller's perimeter: a task blob is deliberately
    ``project_id`` NULL so the hit is org-wide, and a note blob takes the
    project of its NOTE, not of the request. Maintaining it under the
    request's filter was reading the wrong perimeter, and silently: the
    blob DELETE behind ``index_scope='none'`` matched nothing while the
    opt-out looked applied, and on the note side the provenance DELETE
    (org-scoped) succeeded while the blob DELETE did not, leaving a blob
    with the note's text and no provenance -- a row no erase-by-provenance
    path can reach again. Reproduced on both before this existed.

    The previous value comes from the stash ``tenant_session`` writes, not
    from a probe query: this runs on the commit path of every transaction,
    and a statement issued here would also break the callers that reach the
    flush with an aborted transaction and no pending work, which today pass
    through it without emitting SQL.

    What this widens: for the length of the flush the org term still binds,
    and it is the only one that ever governed these rows. What it does not
    cover: the inline ``delete_part_index_now`` helpers, which have the same
    shape and the same pre-existing exposure on a project-scoped request.
    """
    stashed = session.info.get("tenant_gucs")
    prev = stashed[2] if stashed else ""
    if not prev:
        yield
        return
    await session.execute(text("SELECT set_config('app.current_project', '', true)"))
    yield
    # Restored on the clean path only, deliberately: no ``finally``. A
    # statement issued on the failure path lands on a transaction that is
    # already going away, and it does not fail quietly. If the body died in
    # an ORM flush the Session is deactivated, so the restore raises
    # ``PendingRollbackError`` -- a subclass of ``InvalidRequestError``,
    # which is exactly what both flush functions catch and downgrade to a
    # warning: the original error is discarded, the flush returns normally
    # and the caller is told a rolled-back transaction succeeded. Measured:
    # with a project armed an in-window FK violation exited ``tenant_session``
    # with no exception and nothing committed, while the same transaction
    # without a project raised. Nothing is lost by skipping the restore: the
    # blank is ``is_local``, so it dies with the rollback that an in-window
    # failure makes unavoidable, and ``tenant_rollback`` re-arms from the
    # same stash this reads. What it does not cover: an ``InvalidRequestError``
    # raised while the transaction is still healthy leaves the GUC blank for
    # the rest of it; both callers commit or re-arm immediately after, and
    # neither reads anything project-scoped in between.
    await session.execute(
        text("SELECT set_config('app.current_project', :prj, true)"), {"prj": prev}
    )


async def _flush_indexes(session: AsyncSession) -> None:
    """Bring the search indexes and the written references in line with what
    this transaction changed, right before its commit: the words of a source
    are found the instant it lands, its vector is best-effort within 2 s and
    the backfill worker writes the rest.

    What will be rewritten is held first, all at once: the notes whose title
    changed, then every blob in id order. The flushes below write a blob each,
    with an embedding between one and the next (docs/adr/0133)."""
    from sqlalchemy.exc import InvalidRequestError

    from mycelium_core.services import (
        body_references,
        comment_search,
        note_lineage,
        note_search,
        note_title_search,
        task_search,
    )
    from mycelium_core.services.blob_locks import hold_blobs_of_sources

    titles = note_title_search.pending_notes(session)
    sources = [
        *task_search.pending_sources(session),
        *note_title_search.sources_of_notes(titles),
        *note_search.pending_sources(session),
        *comment_search.pending_sources(session),
    ]
    if sources:
        # A session a contained savepoint error left unusable: each flush
        # below skips it and says so.
        with contextlib.suppress(InvalidRequestError):
            async with index_maintenance_scope(session):
                await note_lineage.hold_in_order(session, titles, key_share=True)
                await hold_blobs_of_sources(session, sources)
    await task_search.flush_task_search_dirty(session)
    await note_title_search.flush_note_title_search_dirty(session)
    await note_search.flush_note_search_dirty(session)
    # Comments after both: a comment's blobs inherit its task's or note's
    # tags, and a note merge marks the annotations it moved (docs/adr/0120).
    await comment_search.flush_comment_search_dirty(session)
    # Written references (ADR-0073) after the indexes: a backlink exists
    # exactly when the body that holds it has committed.
    await body_references.flush_body_reference_dirty(session)


@asynccontextmanager
async def tenant_session(
    org_id: str,
    user_id: str,
    project_id: str | None = None,
    *,
    actor_kind: ActorKind = "human_direct",
    actor_subject_id: str | None = None,
    worker_id: uuid.UUID | None = None,
) -> AsyncIterator[AsyncSession]:
    """A transactional session with the tenant GUCs set for RLS.

    The GUCs are ``set_config(..., is_local => true)``: they apply only
    to the current transaction, no leak across pool connections.

    ``actor_kind`` and ``actor_subject_id`` propagate the **type of
    caller** down to ``audit.log``, which reads them via
    ``current_setting`` and persists them on ``activity_log``. The
    default ``human_direct`` keeps every existing call site
    backward-compatible (the test suite and the SPA's REST paths still
    work without changes).

    ``worker_id`` is the working session the caller named on its surface
    (the MCP ``worker_id`` argument, the ``X-Mycelium-Worker`` header). It
    travels like the two above, and the database stamps it on every
    revision and activity row of the transaction (docs/adr/0115). It is
    validated here, before the caller runs anything: a worker that is
    closed, unknown or another caller's is refused as not found, so another
    session's worker never becomes the author of a write. A caller that
    names none is armed by :func:`_needs_worker`.
    """
    # Imported lazily so the services layer (which depends on the models
    # registered at import time) doesn't pull db.py into a circular cycle.
    # The side-effect of the import is what matters: it registers the
    # SQLAlchemy mapper-level event listeners that track task/checklist
    # and note-part mutations into ``session.info``.
    from mycelium_core.services import (  # noqa: F401
        body_references,
        comment_search,
        note_search,
        note_title_search,
        task_search,
    )

    async with _session_on_one_connection() as (session, conn):
        # Explicit begin/commit instead of the ``session.begin()`` context
        # manager: SQLAlchemy forbids further statements after a mid-CM
        # commit, and the two-phase transmit (ADR-0046) must be able to
        # ``tenant_checkpoint`` -- commit the prepared fiscal identifiers and
        # keep working on the same session. Semantics are unchanged for every
        # other caller: begin-on-first-statement (autobegin), commit on clean
        # exit, rollback on exception.
        try:
            # Stashed so ``tenant_rollback`` can re-arm after an ABORTED
            # transaction (an aborted tx cannot be queried for its GUCs).
            worker, needs_worker = "", _needs_worker(actor_kind, actor_subject_id)
            session.info["tenant_gucs"] = (
                org_id,
                user_id,
                project_id or "",
                actor_kind,
                actor_subject_id or "",
                "",
                worker,
                needs_worker,
                "",
            )
            await session.execute(
                text(
                    "SELECT set_config('app.current_org', :org, true),"
                    "       set_config('app.current_user', :usr, true),"
                    "       set_config('app.current_project', :prj, true),"
                    "       set_config('app.current_actor_kind', :ak, true),"
                    "       set_config('app.current_actor_subject', :asubj, true),"
                    "       set_config('app.current_worker', :wrk, true),"
                    "       set_config('app.task_write_needs_worker', :nw, true),"
                    "       set_config('app.lease_fence', '', true)"
                ),
                {
                    "org": org_id,
                    "usr": user_id,
                    "prj": project_id or "",
                    "ak": actor_kind,
                    "asubj": actor_subject_id or "",
                    "wrk": worker,
                    "nw": needs_worker,
                },
            )
            await _admit_credential(session, org_id, actor_subject_id)
            if worker_id is not None:
                # Imported here for the reason the flush hooks above are:
                # the services import this module.
                from mycelium_core.services import agent_workers as workers_svc

                await workers_svc.declare(
                    session,
                    org_id=uuid.UUID(org_id),
                    actor_id=uuid.UUID(user_id),
                    worker_id=worker_id,
                )
            yield session
            await _flush_indexes(session)
            trans = session.sync_session.get_transaction()
            if trans is not None and not trans.is_active:
                # A flush error contained by a savepoint pattern (e.g. the
                # EXCLUDE-overlap 409s) deactivates the outer transaction
                # while the request still renders a handled error response.
                # The old ``session.begin()`` CM rolled this back silently
                # on exit; keep that contract instead of raising
                # PendingRollbackError from an unconditional commit.
                await session.rollback()
            else:
                await session.commit()
        except ForbiddenError as exc:
            await session.rollback()
            worded = await _worded_for_client(session, exc, actor_subject_id)
            if worded is not None:
                raise worded from exc
            raise
        except BaseException:
            await session.rollback()
            raise
        await _after_commit(session, conn)


async def _worded_for_client(
    session: AsyncSession, exc: ForbiddenError, actor_subject_id: str | None
) -> ForbiddenError | None:
    """The refusal of a write with no worker, worded for the browser
    extension when its credential met it; None to leave ``exc`` as it is.

    An extension older than 2.6.5 opens no worker, and shows the server's
    sentence as it comes (measured on the extension at 272363da: the panel
    puts the ``detail`` of a 403 in its alert). The code's own sentence
    tells an agent to open a worker, which a person in the panel cannot do;
    this one tells them to update. Same code, so whatever branches on it
    still does.

    Asked after the rollback, on the refusal's path only: what the
    credential is costs nothing to the writes that pass. The transaction
    the question opens is rolled back with the session."""
    if exc.code is not MessageCode.TASK_WRITE_NEEDS_WORKER or not actor_subject_id:
        return None
    try:
        subject = uuid.UUID(actor_subject_id)
    except ValueError:
        return None
    is_extension = (
        await session.execute(text("SELECT credential_is_browser_extension(:s)"), {"s": subject})
    ).scalar()
    await session.rollback()
    if not is_extension:
        return None
    return ForbiddenError.worded(exc.code, MessageCode.TASK_WRITE_NEEDS_WORKER_EXTENSION)


# The models with no credential of their own whose host is the server: it
# mints each execution a worker (``agent_workers.mint_hosted``), so they are
# asked for one like a model with a token.
_HOSTED_KINDS = frozenset({"agent_run", "human_telegram"})


def _needs_worker(actor_kind: str, actor_subject_id: str | None) -> str:
    """The value of ``app.task_write_needs_worker`` for a caller that has
    named no worker yet.

    While ``task_lease_required_for_agents`` is on, the database refuses a
    write on a task to a model that names no worker: a model with a
    credential of its own (an agent token, over MCP or REST), whose session
    opens one (``worker_open``); and a dispatched run or a Telegram turn,
    whose worker the server mints for the execution
    (``agent_workers.mint_hosted``). The same setting the possession rule
    reads (``task_leases.assert_may_move``).

    The stdio transport is asked too: it calls with an agent token, as HTTP
    does (task 6568cd4d). The classification is ``services.caller``'s."""
    from mycelium_core.services import caller as caller_svc

    if not get_settings().task_lease_required_for_agents:
        return ""
    caller = caller_svc.classify(actor_kind, actor_subject_id)
    needs = caller.is_model and (caller.token_id is not None or caller.kind in _HOSTED_KINDS)
    return "on" if needs else ""


async def arm_worker(session: AsyncSession, worker_id: uuid.UUID) -> None:
    """Make ``worker_id`` the worker of the rest of this transaction.

    Only ``agent_workers.declare`` calls it, after validating the worker as
    open and the caller's own: this sets what the database stamps, and
    checks nothing. The stash ``tenant_rollback`` re-arms from follows."""
    await session.execute(
        text(
            "SELECT set_config('app.current_worker', :wrk, true),"
            "       set_config('app.task_write_needs_worker', '', true)"
        ),
        {"wrk": str(worker_id)},
    )
    stashed = session.info.get("tenant_gucs")
    if stashed is not None:
        session.info["tenant_gucs"] = (*stashed[:6], str(worker_id), "", *stashed[8:])


async def disarm_needs_worker(session: AsyncSession) -> None:
    """Lift ``app.task_write_needs_worker`` for a caller the session kind
    misclassifies for it: a capability a person minted carries the
    capability's subject, which reads as a model's credential, and is the
    person's delegation (``capability_tokens.arm_worker``)."""
    await session.execute(text("SELECT set_config('app.task_write_needs_worker', '', true)"))
    stashed = session.info.get("tenant_gucs")
    if stashed is not None:
        session.info["tenant_gucs"] = (*stashed[:7], "", *stashed[8:])


async def arm_lease_fence(session: AsyncSession, fence: int) -> None:
    """Make ``fence`` the fence every write of this transaction is made
    under: the database refuses a write on a task unless the caller's worker
    holds the task's lease with this fence (migration 0098,
    ``task_write_lease_lost``). Optional: the rule is on the worker's
    identity, and a fence only adds the case of a write from an earlier
    possession arriving in a later one of the same worker."""
    await session.execute(
        text("SELECT set_config('app.lease_fence', :fence, true)"), {"fence": str(int(fence))}
    )
    stashed = session.info.get("tenant_gucs")
    if stashed is not None:
        session.info["tenant_gucs"] = (*stashed[:8], str(int(fence)))


async def _admit_credential(
    session: AsyncSession, org_id: str, actor_subject_id: str | None
) -> None:
    """Refuse an account-wide credential at the door of a personal workspace.

    Here, and not in each adapter, because this is the one place every
    door passes through with the credential it carries: the REST tenant
    context and the part-body stream publish the agent token's id as the
    actor subject, the MCP transport publishes the token behind its
    principal, a capability token publishes itself and the database finds
    the agent token that minted it. An adapter that forgot a check of its
    own would still be stopped here; one that forgot to publish its
    credential would also lose its audit attribution.

    A person's session publishes no subject and is never refused: the
    owner reads their own personal workspace. A subject that is not an
    agent or capability token (an issuer key, a connector, a run) is
    answered true by ``credential_reaches_workspace`` (migration 0059),
    which holds the rule; this only turns its answer into the domain
    error. docs/adr/0101."""
    if not actor_subject_id:
        return
    try:
        subject = uuid.UUID(actor_subject_id)
    except ValueError:
        # Every credential this rule is about is a uuid row id; a subject
        # of another shape names something else.
        return
    reaches = (
        await session.execute(
            text("SELECT credential_reaches_workspace(CAST(:org AS uuid), :subj)"),
            {"org": org_id, "subj": subject},
        )
    ).scalar()
    if reaches is False:
        raise ForbiddenError(MessageCode.AGENT_PERSONAL_WORKSPACE)


async def _capture_gucs(session: AsyncSession) -> tuple[str, ...]:
    row = (
        await session.execute(
            text(
                "SELECT current_setting('app.current_org', true),"
                "       current_setting('app.current_user', true),"
                "       current_setting('app.current_project', true),"
                "       current_setting('app.current_actor_kind', true),"
                "       current_setting('app.current_actor_subject', true),"
                "       current_setting('app.current_role', true),"
                "       current_setting('app.current_worker', true),"
                "       current_setting('app.task_write_needs_worker', true),"
                "       current_setting('app.lease_fence', true)"
            )
        )
    ).one()
    return tuple(v or "" for v in row)


_REARM_GUCS = text(
    "SELECT set_config('app.current_org', :org, true),"
    "       set_config('app.current_user', :usr, true),"
    "       set_config('app.current_project', :prj, true),"
    "       set_config('app.current_actor_kind', :ak, true),"
    "       set_config('app.current_actor_subject', :asubj, true),"
    "       set_config('app.current_role', :role, true),"
    "       set_config('app.current_worker', :wrk, true),"
    "       set_config('app.task_write_needs_worker', :nw, true),"
    "       set_config('app.lease_fence', :fence, true)"
)

#: What a request says of itself in its own workspace, put down: the values
#: :func:`as_tenant` sets while the session acts in another one.
_NO_REQUEST = {"prj": "", "role": "", "wrk": "", "nw": "", "fence": ""}

#: ``session.info`` key of the tenant settings to re-arm when the session's
#: next transaction begins (:func:`_rearm_at_begin`).
_GUCS_AT_NEXT_BEGIN = "tenant_gucs_at_next_begin"


def _rearm_at_begin(session: Session, transaction: object, connection: Connection) -> None:
    """``after_begin`` hook: the first statement of the transaction that
    follows a checkpoint or a rollback sets the tenant settings back, before
    the statement that began it runs, so RLS never sees a statement without
    its tenant context. Once: the settings are popped."""
    captured = session.info.pop(_GUCS_AT_NEXT_BEGIN, None)
    if captured is None:
        return
    connection.execute(
        _REARM_GUCS,
        {
            "org": captured[0],
            "usr": captured[1],
            "prj": captured[2],
            "ak": captured[3],
            "asubj": captured[4],
            "role": captured[5],
            "wrk": captured[6],
            "nw": captured[7],
            "fence": captured[8] if len(captured) > 8 else "",
        },
    )


def _rearm_at_next_begin(session: AsyncSession, captured: tuple[str, ...]) -> None:
    """Re-arm ``captured`` when the next transaction begins, not now.

    Re-arming now would open that transaction at once: the session would sit
    ``idle in transaction`` until its next statement, holding a pool
    connection and the vacuum horizon (``backend_xmin``) through whatever the
    caller waits on in between, which is the network call the checkpoint is
    there to make outside a transaction (task ed06b8ef, round 2; measured on
    the eager re-arm: no relation lock, but ``backend_xmin`` set)."""
    session.info[_GUCS_AT_NEXT_BEGIN] = captured
    sync = session.sync_session
    if not event.contains(sync, "after_begin", _rearm_at_begin):
        event.listen(sync, "after_begin", _rearm_at_begin)


async def tenant_checkpoint(session: AsyncSession) -> None:
    """Commit the current tenant transaction; the next one gets the GUCs back.

    The durability primitive of the two-phase transmit (ADR-0046): phase 1
    calls this to make the fiscal identifiers (numero, ProgressivoInvio,
    NomeFile, frozen XML) durable BEFORE the SdI dispatch, releasing the row
    locks; the caller keeps using the same session afterwards.

    The GUCs are ``set_config(..., is_local => true)`` = transaction-local,
    so they die with the commit; this helper captures every tenant GUC
    (including ``app.current_role``, pinned to ``member`` by the public-API
    issuer-key path) and restores it as the FIRST statement of the next
    transaction -- RLS never sees a statement without its tenant context.
    No transaction is open between the commit and the caller's next
    statement, so a caller may wait on the network there (the SdI dispatch,
    a notification send) holding nothing in the database.

    The task/note search-dirty flush hooks run before the commit, exactly as
    at the end of ``tenant_session``, so an FTS blob never lags the source
    row it indexes. CAVEAT: only the ``app.current_*`` GUC set is captured;
    do not checkpoint inside a ``with_actor`` or ``kg_allow_erase`` window
    (any other transaction-local GUC is silently dropped).
    """
    captured = await _capture_gucs(session)
    await _flush_indexes(session)
    await session.commit()
    _rearm_at_next_begin(session, captured)


async def tenant_rollback(session: AsyncSession) -> None:
    """Roll back the current tenant transaction; the next one gets the GUCs
    back, so the caller can keep using the session (mirror of
    ``tenant_checkpoint`` for the abort path, e.g. the SdI-notification
    redelivery dedupe that rolls back a duplicate ingest).

    The GUCs are re-armed from the values stashed at ``tenant_session`` open
    (an aborted transaction cannot be queried), so a mid-request
    ``app.current_role`` pin or ``with_actor`` override is NOT restored --
    use only on paths that set neither (the system ingest paths)."""
    captured = session.info.get("tenant_gucs")
    await session.rollback()
    if captured is not None:
        _rearm_at_next_begin(session, captured)


async def deadline(session: AsyncSession, after: datetime.timedelta) -> datetime.datetime:
    """The instant ``after`` from now, on the database's clock.

    For a deadline the database enforces: a credential's expiry or a grace
    window that a SQL function compares with ``now()``. Written from the
    process's clock, it is compared with a different one: the pod's and the
    managed Postgres's in production, the host's and the container VM's in
    a test run. The skew between them is added to every lifetime, and a
    ceiling the code states (a capability token lives at most an hour) is
    exceeded by exactly that much. One clock writes and compares it.

    ``now()`` is the start of the current transaction, so in a long
    transaction the deadline comes out earlier, never later: a lifetime is
    shortened by the time already spent, which errs on the side a bound is
    for.
    """
    now: datetime.datetime = (await session.execute(text("SELECT now()"))).scalar_one()
    return now + after


@asynccontextmanager
async def admin_session(*, actor_kind: ActorKind = "system") -> AsyncIterator[AsyncSession]:
    """A no-tenant session: sets the actor kind but never ``app.current_org``.

    Used by the worker to enumerate workspaces before fanning out into a
    per-org ``tenant_session`` (and by bootstrap/migrations/tests). Under
    RLS this session is fail-closed for org-scoped tables EXCEPT the
    enumeration tables (``organizations``, ``memberships``,
    ``google_calendar_subscriptions``), which carry a ``FOR SELECT`` policy
    that opens to a system session with no current org (migration 0029).
    So a ``system`` caller can list every workspace and resolve its owner,
    yet still sees nothing in tasks/notifications/etc. until it narrows to
    a single org via ``tenant_session``.

    ``actor_kind`` defaults to ``system`` so audit rows from this path are
    attributed to a system actor and the enumeration policies apply;
    callers can override (e.g. a CLI acting for a specific operator), but a
    non-system kind sees no org-scoped rows at all (fail-closed).
    """
    async with _session_on_one_connection() as (session, conn):
        async with session.begin():
            await session.execute(
                text(
                    "SELECT set_config('app.current_actor_kind', :ak, true),"
                    "       set_config('app.current_actor_subject', '', true)"
                ),
                {"ak": actor_kind},
            )
            yield session
        await _after_commit(session, conn)


@asynccontextmanager
async def as_report_source(session: AsyncSession, source_id: uuid.UUID) -> AsyncIterator[None]:
    """Read and write as the paired installation ``source_id`` for a window
    of the current transaction: the policies of ``user_reports`` and its
    messages then admit the reports that installation filed, and nothing
    else of any workspace (migration 0110).

    Called only by the intake service, after the request's signature has
    verified against that installation's key: this is the one place the
    setting is made, as ``tenant_session`` is for ``app.current_org``."""
    saved = (
        await session.execute(text("SELECT current_setting('app.current_report_source', true)"))
    ).scalar_one()
    await session.execute(
        text("SELECT set_config('app.current_report_source', :src, true)"),
        {"src": str(source_id)},
    )
    try:
        yield
    finally:
        await session.execute(
            text("SELECT set_config('app.current_report_source', :src, true)"),
            {"src": saved or ""},
        )


@asynccontextmanager
async def with_actor(
    session: AsyncSession,
    *,
    actor_kind: ActorKind,
    actor_subject_id: str | None = None,
) -> AsyncIterator[None]:
    """Temporarily shift the GUC ``actor_kind`` + ``actor_subject``
    within an already-open session.

    Use case: ``services/agent_runtime.start_run`` opens nothing of
    its own (the caller hands it a tenant session), yet the audit
    rows it produces should read ``actor_kind='agent_run'`` rather
    than the caller's kind. The contextmanager saves the current
    GUC values, sets the new ones, and restores them on exit so the
    rest of the caller's transaction is unaffected.

    Because ``set_config(..., true)`` is transaction-local, the
    restore-on-exit pattern is safe: we never leak across connections,
    we only narrow a window inside one transaction.

    The caller's worker is not the new actor's: inside the window the rows
    belong to the actor it names (a run), so the worker settings are armed
    for that actor, with no worker, and restored on exit. A run is asked for
    one (:func:`_needs_worker`), and its host mints it inside the window
    (``agent_workers.mint_hosted``).
    """
    saved = (
        await session.execute(
            text(
                "SELECT current_setting('app.current_actor_kind', true),"
                "       current_setting('app.current_actor_subject', true),"
                "       current_setting('app.current_worker', true),"
                "       current_setting('app.task_write_needs_worker', true),"
                "       current_setting('app.lease_fence', true)"
            )
        )
    ).one()
    saved_kind = saved[0] or "human_direct"
    saved_subj = saved[1] or ""
    worker, needs_worker = "", _needs_worker(actor_kind, actor_subject_id)
    await session.execute(
        text(
            "SELECT set_config('app.current_actor_kind', :ak, true),"
            "       set_config('app.current_actor_subject', :asubj, true),"
            "       set_config('app.current_worker', :wrk, true),"
            "       set_config('app.task_write_needs_worker', :nw, true),"
            "       set_config('app.lease_fence', '', true)"
        ),
        {"ak": actor_kind, "asubj": actor_subject_id or "", "wrk": worker, "nw": needs_worker},
    )
    try:
        yield
    finally:
        await session.execute(
            text(
                "SELECT set_config('app.current_actor_kind', :ak, true),"
                "       set_config('app.current_actor_subject', :asubj, true),"
                "       set_config('app.current_worker', :wrk, true),"
                "       set_config('app.task_write_needs_worker', :nw, true),"
                "       set_config('app.lease_fence', :fence, true)"
            ),
            {
                "ak": saved_kind,
                "asubj": saved_subj,
                "wrk": saved[2] or "",
                "nw": saved[3] or "",
                "fence": saved[4] or "",
            },
        )


@asynccontextmanager
async def as_tenant(
    session: AsyncSession,
    *,
    org_id: str | uuid.UUID,
    user_id: str | uuid.UUID,
) -> AsyncIterator[None]:
    """Temporarily act as a tenant inside an already-open session.

    Sibling of ``with_actor`` next door, and the same mechanism: the
    GUCs are ``set_config(..., is_local => true)``, so this narrows a
    window inside one transaction and leaks across nothing.

    Use case, and the reason it is not merely a convenience: the device
    authorization grant's collection step runs on an UNAUTHENTICATED
    request. A device polling with its own code carries no session, so
    the request has no tenant of its own, yet what it collects must be
    minted as the person who approved it, in the workspace they approved
    it in. The alternative shapes are both worse. Opening a second,
    tenant-scoped session would put the claim and the mint in different
    transactions, and the whole point of that pair is that a failure in
    the mint rolls the claim back. Relaxing the row-level policy on
    ``ai_assistants`` so an untenanted insert could pass would trade a
    narrow window for a standing hole.

    The caller is responsible for having established, from stored state
    rather than from the request, WHICH tenant this is: here, the
    approver recorded on the row when they answered.

    What the request says of ITSELF in its own workspace is put down for the
    window: the role it acts as, the project it is confined to, its worker,
    that worker's fence. They were left in place until 21 December 2026, and
    decided in the other workspace: a reporter acting as a guest at home was
    refused there, and one acting as a member passed the check of a person
    who had left it (task 83019a33). With no role published the person's
    stored membership decides (``rbac.acting_role``). The actor kind stays:
    it says what the caller is, which no workspace changes.
    """
    org, usr, prj, kind, subject, role, worker, needs_worker, fence = await _capture_gucs(session)
    await session.execute(
        _REARM_GUCS,
        {
            **_NO_REQUEST,
            "org": str(org_id),
            "usr": str(user_id),
            "ak": kind,
            "asubj": subject,
        },
    )
    try:
        yield
    finally:
        await session.execute(
            _REARM_GUCS,
            {
                "org": org,
                "usr": usr,
                "prj": prj,
                "ak": kind,
                "asubj": subject,
                "role": role,
                "wrk": worker,
                "nw": needs_worker,
                "fence": fence,
            },
        )
