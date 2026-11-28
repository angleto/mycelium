"""A refresh family can carry a deadline (docs/adr/0084).

The session a person unlocks a terminal with ends a fixed time after the
unlock, however it is refreshed. Each refresh row carries the family's
deadline so a rotation hands it on and no row is minted past it. NULL for
every existing row and for the web's sessions, which keep sliding.

Revision ID: 0042
Revises: 0041
Create Date: 2026-11-27
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0042"
down_revision: str | None = "0041"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "refresh_tokens",
        sa.Column("family_expires_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("refresh_tokens", "family_expires_at")
