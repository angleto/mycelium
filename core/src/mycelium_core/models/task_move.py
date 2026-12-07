"""A move of a task's state, as the author of a round reads it (migration
0060, task b871a510, docs/adr/0102).

A lease says who held the task; a move says who moved it. A model can move a
task it does not hold (a dispatched run, a Telegram turn: neither presents a
token, so neither is asked for a lease), and the work it did then reached
the checking station with no record of whose it was (fifth verification of
task b871a510). Every change of state writes one row here: the round it was
made in, whether the state it left was a checking station at that moment,
and who made it, by class, worker and principal.

The activity log already has the caller's kind and subject, but not the
principal behind them, the round, nor the station flag as it was at the
move, which a person may change afterwards: the same reason a lease stamps
``in_station`` when it is taken.
"""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, OrgScopedMixin, UUIDPKMixin


class TaskMove(UUIDPKMixin, OrgScopedMixin, Base):
    __tablename__ = "task_moves"
    __table_args__ = (Index("ix_task_moves_task_id_work_round", "task_id", "work_round"),)

    task_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    # The round the move was made in: the one a reopen leaves, for a reopen.
    work_round: Mapped[int] = mapped_column(Integer, nullable=False)
    from_state_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("workflow_states.id", ondelete="SET NULL"), nullable=True
    )
    into_state_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("workflow_states.id", ondelete="SET NULL"), nullable=True
    )
    # The state it left was a checking station at the move: moving out of
    # one is a check's outcome, not work.
    from_station: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # ``caller.CallerClass`` of the mover. Only a model's move is work an
    # author did (``task_leases.round_author``): a person's is the person's.
    mover_class: Mapped[str] = mapped_column(String(16), nullable=False)
    worker_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("agent_workers.id", ondelete="SET NULL"), nullable=True
    )
    # The identity the mover acted for: the assistant's for an assistant's
    # token or for a run of a task assigned to an assistant, the person's
    # for a person's token or a Telegram turn.
    principal_identity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("identities.id", ondelete="SET NULL"), nullable=True
    )
    # False for a model whose principal the server could not name (a run of
    # a task no assistant is assigned to, a credential kind with no
    # identity): its work cannot be told apart from anybody's, and no model
    # checks it. Kept apart from a NULL principal, which is also what an
    # identity deleted afterwards leaves.
    principal_named: Mapped[bool] = mapped_column(Boolean, nullable=False)
    moved_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=sql_text("now()"), nullable=False
    )
    # ``move``, a change of state; ``take``, a possession taken: the insert
    # of a lease writes one (trigger ``trg_task_leases_record_take``,
    # migration 0063), from its holder and the round and station flag it
    # was taken in; ``handoff``, the holder passing the work into the
    # checking station the move entered, recorded with the round the task
    # is in after the move (a move records the round it left). The authors
    # of a round (``round_author``) are read from these rows alone, not from
    # the leases nor from the task, which the application updates.
    kind: Mapped[str] = mapped_column(String(8), nullable=False, server_default=sql_text("'move'"))
