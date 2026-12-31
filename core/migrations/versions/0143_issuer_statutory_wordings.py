"""Add configurable statutory invoice wordings on issuer profiles.

Revision ID: 0143
Revises: 0142
Create Date: 2026-12-31
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0143"
down_revision: str | None = "0142"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "issuer_profiles",
        sa.Column("statutory_causali", postgresql.ARRAY(sa.Text()), nullable=True),
    )
    op.add_column(
        "issuer_profiles",
        sa.Column("stamp_duty_wording", sa.String(300), nullable=True),
    )
    op.create_check_constraint(
        "statutory_causali_bounds",
        "issuer_profiles",
        "statutory_causali IS NULL OR "
        "(cardinality(statutory_causali) >= 1 AND cardinality(statutory_causali) <= 10)",
    )
    op.create_check_constraint(
        "stamp_duty_wording_nonblank",
        "issuer_profiles",
        "stamp_duty_wording IS NULL OR btrim(stamp_duty_wording) <> ''",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_constraint(
        "stamp_duty_wording_nonblank",
        "issuer_profiles",
        type_="check",
    )
    op.drop_constraint(
        "statutory_causali_bounds",
        "issuer_profiles",
        type_="check",
    )
    op.drop_column("issuer_profiles", "stamp_duty_wording")
    op.drop_column("issuer_profiles", "statutory_causali")
