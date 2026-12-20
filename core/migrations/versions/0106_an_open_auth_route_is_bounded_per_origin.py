"""An open auth route is bounded per origin (task 00e6eb46).

``auth_throttle``
    One row per bucket: a route class charged by one network origin, or the
    mail sent to one address. A fixed-window counter maintained by one atomic
    upsert in ``mycelium_core.services.auth_throttle``. The bucket is a
    SHA-256 digest of its key, so neither an address nor a mail address is
    stored in clear; rows whose window has ended are deleted by the same
    service, so nothing outlives one window.

No tenant: the routes it serves run before any workspace is known, as
``password_reset_tokens`` does, so the table carries no org and no row-level
policy, and the application role gets the four verbs it uses.

Revision ID: 0106
Revises: 0105
Create Date: 2026-12-18
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0106"
down_revision: str | None = "0105"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_T = "auth_throttle"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        _T,
        sa.Column("bucket", sa.String(64), nullable=False),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("bucket", name="pk_auth_throttle"),
    )
    op.create_index("ix_auth_throttle_window_start", _T, ["window_start"])
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {_T} TO mycelium_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(f"REVOKE ALL ON TABLE {_T} FROM mycelium_app")
    op.drop_index("ix_auth_throttle_window_start", table_name=_T)
    op.drop_table(_T)
