"""A decision request names the worker that asked it (task 5f5e8241).

``decision_requests.worker_id``
    The working session of the call that wrote the request: what tells
    apart two sessions sharing one agent token, whose identity and token
    are the same (``created_by_identity_id``, ``created_by_subject``).
    Written by the database and by nobody else, as on the tables of
    migration 0079: the ``stamp_current_worker()`` trigger of that migration
    sets it from ``app.current_worker``, which ``db.tenant_session`` arms
    only for a worker validated as open and the caller's own. A value an
    insert carries is overwritten. The application role has no UPDATE grant
    on the column (0097 grants UPDATE by column), so it is never rewritten.

    A foreign key to ``agent_workers`` with ``ON DELETE SET NULL``: a
    request outlives a worker that is purged, and then names none. The
    update guard of 0097 does not watch the column, so that cascade is
    admitted on an answered request too.

    Requests written before this revision name no worker: which session
    wrote them was never recorded, so there is nothing to fill them from.

Downgrade drops the trigger and the column.

Revision ID: 0119
Revises: 0118
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision: str = "0119"
down_revision: str | None = "0118"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_T = "decision_requests"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(_T, sa.Column("worker_id", PG_UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        f"fk_{_T}_worker_id_agent_workers",
        _T,
        "agent_workers",
        ["worker_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(f"ix_{_T}_worker_id", _T, ["worker_id"])
    op.execute(
        f"CREATE TRIGGER trg_{_T}_stamp_worker BEFORE INSERT ON {_T} "
        "FOR EACH ROW EXECUTE FUNCTION stamp_current_worker()"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(f"DROP TRIGGER IF EXISTS trg_{_T}_stamp_worker ON {_T}")
    op.drop_index(f"ix_{_T}_worker_id", table_name=_T)
    op.drop_constraint(f"fk_{_T}_worker_id_agent_workers", _T, type_="foreignkey")
    op.drop_column(_T, "worker_id")
