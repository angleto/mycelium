"""More presets for how often a pull connector reads on its own.

``ingest_connectors.sync_interval`` accepts every 15 and 30 minutes and every
3, 6 and 12 hours besides ``manual``, ``hourly`` and ``daily``. Only the check
constraint changes: the column is eight characters and every new value fits.
Nothing is backfilled.

Revision ID: 0055
Revises: 0054
Create Date: 2026-12-05
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0055"
down_revision: str | None = "0054"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NAME = "ck_ingest_connectors_sync_interval"
_NEW = "('manual', '15m', '30m', 'hourly', '3h', '6h', '12h', 'daily')"
_OLD = "('manual', 'hourly', 'daily')"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_constraint(_NAME, "ingest_connectors", type_="check")
    op.create_check_constraint(
        _NAME, "ingest_connectors", f"sync_interval IS NULL OR sync_interval IN {_NEW}"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    # A connector on a new preset reads every hour after a downgrade.
    op.execute(
        "UPDATE ingest_connectors SET sync_interval = 'hourly' "
        "WHERE sync_interval IN ('15m', '30m', '3h', '6h', '12h')"
    )
    op.drop_constraint(_NAME, "ingest_connectors", type_="check")
    op.create_check_constraint(
        _NAME, "ingest_connectors", f"sync_interval IS NULL OR sync_interval IN {_OLD}"
    )
