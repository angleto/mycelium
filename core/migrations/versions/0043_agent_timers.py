"""An agent's timer belongs to its worker (docs/adr/0083).

``time_entries.worker_id``  the worker an agent ran the timer as; NULL for a
                     person's entries and for every existing row, which no
                     worker started. No ``ON DELETE``: a worker is deleted
                     only with its workspace, and an entry must not become
                     the person's time by losing its worker.

``uq_time_entries_running_task``  one running timer per person and task, now
                     over the person's own entries only: an agent timing the
                     task the person is timing is the ordinary case.

``uq_time_entries_running_worker``  one running timer per worker. A worker is
                     one agent session, serial within itself as a person is;
                     agents run in parallel with each other and with the
                     person through their own workers.

``ck_time_entries_interval``  admits an entry that ends where it starts. An
                     agent that dies before any later sign of life ends its
                     timer at its start: it counted nothing, and the row
                     still says it ran.

Revision ID: 0043
Revises: 0042
Create Date: 2026-11-28
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision: str = "0043"
down_revision: str | None = "0042"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "time_entries",
        sa.Column(
            "worker_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("agent_workers.id", name="fk_time_entries_worker_id_agent_workers"),
            nullable=True,
        ),
    )
    op.drop_index("uq_time_entries_running_task", table_name="time_entries")
    op.create_index(
        "uq_time_entries_running_task",
        "time_entries",
        ["org_id", "user_id", "task_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL AND worker_id IS NULL"),
    )
    op.create_index(
        "uq_time_entries_running_worker",
        "time_entries",
        ["worker_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.drop_constraint(op.f("ck_time_entries_interval"), "time_entries", type_="check")
    op.create_check_constraint(
        op.f("ck_time_entries_interval"),
        "time_entries",
        "ended_at IS NULL OR ended_at >= started_at",
    )


def downgrade() -> None:
    # Without worker_id an agent's running timer would be the person's, and
    # would collide with the person's own on the same task in the index put
    # back below. The rollback ends them now, as closing their workers would.
    op.execute(
        "UPDATE time_entries SET"
        " accumulated_seconds = accumulated_seconds"
        " + COALESCE(FLOOR(EXTRACT(EPOCH FROM now() - resumed_at))::int, 0),"
        " duration_seconds = accumulated_seconds"
        " + COALESCE(FLOOR(EXTRACT(EPOCH FROM now() - resumed_at))::int, 0),"
        " ended_at = GREATEST(started_at, now()), resumed_at = NULL, version = version + 1"
        " WHERE worker_id IS NOT NULL AND ended_at IS NULL"
    )
    # An agent's entry that ended where it started is a true record the old
    # check cannot hold. NOT VALID keeps it and binds every later write.
    op.drop_constraint(op.f("ck_time_entries_interval"), "time_entries", type_="check")
    op.execute(
        "ALTER TABLE time_entries ADD CONSTRAINT ck_time_entries_interval"
        " CHECK (ended_at IS NULL OR ended_at > started_at) NOT VALID"
    )
    op.drop_index("uq_time_entries_running_worker", table_name="time_entries")
    op.drop_index("uq_time_entries_running_task", table_name="time_entries")
    op.create_index(
        "uq_time_entries_running_task",
        "time_entries",
        ["org_id", "user_id", "task_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.drop_column("time_entries", "worker_id")
