"""A pull connector's automatic categorisation can be turned off.

``ingest_connectors.type_from_speakers``: whether the sync tags a note memo,
call or meeting from how many people speak (docs/adr/0097, decision 8). On for
every existing row, so nothing changes until a person turns it off. A push
connector carries it too, unused: a column that only a pull row may set would
need a check constraint for no behaviour.

Revision ID: 0056
Revises: 0055
Create Date: 2026-12-05
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0056"
down_revision: str | None = "0055"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "ingest_connectors",
        sa.Column(
            "type_from_speakers", sa.Boolean(), nullable=False, server_default=sa.text("true")
        ),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("ingest_connectors", "type_from_speakers")
