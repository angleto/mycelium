"""Possession of a task: who holds it, until when, and how it ended.

State says where a task is. Possession says who is on it right now, and
until when. Mycelium modelled the first and not the second, and the
collisions between concurrent agent sessions are all that absence: two
sessions pull the same task because nothing says it is taken; a session
moves a task on and keeps working because it had nothing to hand back;
a session dies and the task is held forever because nothing expires.

The invariant is the partial unique index ``uq_task_leases_live`` on
``task_id WHERE released_at IS NULL``, not any check in this file: at
most one live lease per task, decided by the datastore. Acquiring is an
INSERT that wins or loses on it, which is what makes ``pull`` a single
round trip rather than the read-then-write that fifteen callers of one
deterministic ranking all lose.

Expiry is not in the index predicate (an index cannot depend on the
clock), so "live" at the index and "live" to a caller are different
questions: :meth:`is_live` answers the second and is the one services
ask. A row past its deadline that the sweep has not reached yet still
occupies the index, which is harmless -- acquiring past an expired lease
goes through the reclaim path, never around it.

Migration 0017 carries the full argument, including why this exists
after a closed design refused a lease table.
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    DateTime,
    FetchedValue,
    ForeignKey,
    Integer,
    Numeric,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import (
    Base,
    OrgScopedMixin,
    TimestampMixin,
    UUIDPKMixin,
    VersionMixin,
)


class LeaseRelease(enum.StrEnum):
    """Why a possession ended. Four of the five are somebody's decision;
    ``expired`` is the absence of one.

    ``handoff`` is the load-bearing value. A lease is held for the
    duration of ONE workflow state, so moving the task to a different
    non-terminal state ends it -- that is what makes "moved it on and
    carried on working" a refused write rather than a discouraged habit.
    The next station's worker takes its own lease.

    ``done`` is the same event into a terminal state, kept apart because
    a reader asking "what did this holder hand off" must not be answered
    with work that was finished rather than passed on.

    ``preempted`` is the owner taking a task back from a holder. It is
    not a failure, and it is distinguished from ``expired`` so that a
    sweep's numbers stay a measure of sessions that died.
    """

    handoff = "handoff"
    done = "done"
    explicit = "explicit"
    expired = "expired"
    preempted = "preempted"


class TaskLease(UUIDPKMixin, OrgScopedMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "task_leases"

    task_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )

    # Who holds it. ``holder_worker_id`` is the discriminator, and it is
    # NULLABLE, which is the whole compatibility story: a session that
    # opened a worker (``agent_workers``) is held by that worker, and a
    # caller that never opened one -- the web UI, the CLI, the scheduler
    # -- is held by its user. Making it NOT NULL would oblige every one
    # of those to open a worker, which is writing a contract for clients
    # that do not exist yet.
    #
    # A FK to a server-minted row rather than a string the caller picks,
    # because a name a client invents can collide by accident and nothing
    # would notice: the server would believe one worker held both leases,
    # and a renewal from either would extend the other's possession. The
    # credential cannot do this job either -- one authorization covers
    # every session on a machine, and the transport is stateless on
    # purpose, so nothing in a request distinguishes them.
    #
    # The other three record what the request already carried, so
    # attribution survives without ever being consulted as authority.
    holder_worker_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("agent_workers.id", ondelete="SET NULL"),
        nullable=True,
    )
    # SET NULL, not CASCADE, here and on ``state_id``: a lease is spend the
    # budget is read from and a take a round's authors are read from, and
    # neither goes with the delete of a user or of a state no task is in
    # (migration 0063, eleventh verification).
    holder_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    holder_identity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("identities.id", ondelete="SET NULL"),
        nullable=True,
    )
    # No FK: tokens rotate routinely and the record of who held what has
    # to survive the rotation.
    holder_token_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)

    # The state the possession was taken for. Leaving it ends the lease.
    state_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workflow_states.id", ondelete="SET NULL"),
        nullable=True,
    )

    acquired_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    renewed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    released_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    release_reason: Mapped[str | None] = mapped_column(Text(), nullable=True)

    # Monotone per task. A holder that was reclaimed and comes back
    # carries an old fence and is refused, instead of writing over
    # whoever holds the task now.
    fence: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("1"))

    # The task's ``work_round`` when the possession was taken (migration
    # 0060). The close guard counts a holder as an author of the work only
    # in the round the task is in now: work held before the task was last
    # reopened was closed once, and is not the work being checked.
    work_round: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    # Whether the state it was taken for was a checking station when it was
    # taken (migration 0060). Holding a task outside a station is authoring
    # its work, holding it in one is checking it; read as it was, so a state
    # flagged as a station later does not turn work into a check.
    in_station: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))
    # Whether a model took it (migration 0129), written by the database from
    # the caller. Kept rather than read off ``holder_worker_id``, which goes
    # NULL with the worker's row and which a person may have too.
    by_model: Mapped[bool] = mapped_column(nullable=False, server_default=text("false"))

    # What the holder says the possession cost it, reported on the move that
    # ends it (migration 0061): tokens, and credits where
    # its provider bills in them. NULL: not reported. The time is not here
    # because the server has it (``acquired_at`` to ``released_at``). Read
    # by the record of a verification and by the task's budget.
    cost_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cost_credits: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)

    # What the take or the last renewal granted, so the worker's activity
    # can push the deadline again without asking (migration 0098,
    # ``task_leases_keep_alive``): the TTL asked for, clamped to its bounds;
    # and for a model on a task with a budget in seconds, the whole seconds
    # the task's other possessions had spent, from which the database caps
    # the push at what the budget leaves. NULL ttl: taken before 0098, pushed
    # by the configured default. NULL spend: no budget bounded the grant.
    ttl_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    budget_spent_before: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # When the holder last wrote on the task, stamped by the database on each
    # write it lets through for the live holder (migration 0098,
    # ``task_write_lease_lost``). NULL: no write since the take. Marked as
    # the database's so a take does not name it: the application holds only
    # UPDATE on it, and a take that inserted NULL would need INSERT too.
    touched_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=FetchedValue()
    )

    def is_live(self, now: dt.datetime) -> bool:
        """Live to a CALLER: unreleased and not past its deadline.

        Distinct from live to the index, which knows only about
        ``released_at`` because a unique index cannot read the clock. A
        row that is live here is always live there; the converse is what
        the sweep exists to close.
        """
        return self.released_at is None and self.expires_at > now

    def idle_since(self, now: dt.datetime, idle_after: dt.timedelta) -> dt.datetime | None:
        """Since when a live holder has not written on the task, once that
        is longer than ``idle_after``; None otherwise.

        A lease no longer lapses while its worker is alive (migration 0098),
        so a worker alive and done with the task would hold it forever
        without a sign. This is the sign, shown to the person on every
        surface that lists a lease; the possession itself is not touched,
        taking it back is the person's call.
        """
        if not self.is_live(now):
            return None
        since = self.touched_at or self.acquired_at
        return since if now - since > idle_after else None
