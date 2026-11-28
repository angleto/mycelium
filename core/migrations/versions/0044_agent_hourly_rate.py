"""What a client pays for an hour of an agent's work (docs/adr/0083).

``client_profile.agent_hourly_rate``  NULL means the client's
                     ``hourly_rate``: an agent entry snapshots this rate at
                     its start, or the person's when there is none.

Revision ID: 0044
Revises: 0043
Create Date: 2026-11-28
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0044"
down_revision: str | None = "0043"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "client_profile",
        sa.Column("agent_hourly_rate", sa.Numeric(12, 2), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("client_profile", "agent_hourly_rate")
