"""A pull connector can take over a push connector (docs/adr/0097, decision 9).

``ingest_connectors.takes_over_connector_id`` names the push connector whose
deliveries of the same source a pull connector binds before it writes
anything: a recording a zap already delivered keeps its note instead of
arriving a second time. It is set when the pull connector is created, never
on a push row, and cleared if the push connector row is ever deleted (a
revoked connector stays a row, so revoking it does not clear it).

Nothing is backfilled: no pull connector existed with a takeover before.

Revision ID: 0054
Revises: 0053
Create Date: 2026-12-05
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision: str = "0054"
down_revision: str | None = "0053"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "ingest_connectors",
        sa.Column(
            "takes_over_connector_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("ingest_connectors.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        "ck_ingest_connectors_takeover_is_pull",
        "ingest_connectors",
        "takes_over_connector_id IS NULL OR mode = 'pull'",
    )


def downgrade() -> None:
    op.drop_constraint("ck_ingest_connectors_takeover_is_pull", "ingest_connectors", type_="check")
    op.drop_column("ingest_connectors", "takes_over_connector_id")
