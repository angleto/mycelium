"""A one-time code is accepted once (task 130afcb6).

``users.mfa_last_step`` holds the 30-second step of the last TOTP accepted for
an account, and a code of that step or of an earlier one is refused. Nothing
held it before: measured on 9d0e5dbe, the same code signed in twice, and stayed
good for about 90 seconds.

Upgrade writes no row: with no step held, the first code of each account is
accepted as it was. Downgrade drops the steps, so a code used in the last 90
seconds is accepted again.

Revision ID: 0140
Revises: 0139
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0140"
down_revision: str | None = "0139"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("users", sa.Column("mfa_last_step", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("users", "mfa_last_step")
