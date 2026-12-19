"""A failed login slows the unrecognised client, never locks the account (task
199d282a, docs/adr/0126).

``auth_login_failures``
    One row per claimed address or per trusted device: the attempts charged
    since the last session it opened, when the last one was charged, and the
    instant before which the next attempt is refused. The bucket is a
    SHA-256 digest, so no address is stored in clear; a row is deleted by
    the next write once ``auth_login_failure_memory_seconds`` have passed
    since its last charge.

``users.failed_login_count``, ``users.locked_until``
    Dropped. They locked the account itself, refusing even the right
    password, and existed only for accounts, so a lock told an attacker
    which addresses had one. Any lock in force is lost with them, and that
    is the intent: the new schedule starts from nothing.

Downgrade restores the two columns empty (no lock, no count) and drops the
table: the schedule's state has no meaning for the lockout.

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

_T = "auth_login_failures"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        _T,
        sa.Column("bucket", sa.String(64), nullable=False),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column("last_failure_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("not_before", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("bucket", name="pk_auth_login_failures"),
    )
    op.create_index("ix_auth_login_failures_last_failure_at", _T, ["last_failure_at"])
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {_T} TO mycelium_app")
    op.drop_column("users", "locked_until")
    op.drop_column("users", "failed_login_count")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "users",
        sa.Column("failed_login_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column("users", sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True))
    op.execute(f"REVOKE ALL ON TABLE {_T} FROM mycelium_app")
    op.drop_index("ix_auth_login_failures_last_failure_at", table_name=_T)
    op.drop_table(_T)
