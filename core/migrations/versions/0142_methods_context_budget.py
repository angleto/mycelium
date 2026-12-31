"""Add per-person methods context budget ceilings and startup text override (task 7d00549c).

Revision ID: 0142
Revises: 0141
Create Date: 2026-12-31
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0142"
down_revision: str | None = "0141"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "users",
        sa.Column("methods_startup_ceiling_chars", sa.Integer(), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("methods_event_ceiling_chars", sa.Integer(), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column("methods_startup_text_override", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "ck_users_methods_startup_ceiling_min",
        "users",
        "methods_startup_ceiling_chars IS NULL OR methods_startup_ceiling_chars >= 200",
    )
    op.create_check_constraint(
        "ck_users_methods_event_ceiling_min",
        "users",
        "methods_event_ceiling_chars IS NULL OR methods_event_ceiling_chars >= 200",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_constraint("ck_users_methods_event_ceiling_min", "users", type_="check")
    op.drop_constraint("ck_users_methods_startup_ceiling_min", "users", type_="check")
    op.drop_column("users", "methods_startup_text_override")
    op.drop_column("users", "methods_event_ceiling_chars")
    op.drop_column("users", "methods_startup_ceiling_chars")
