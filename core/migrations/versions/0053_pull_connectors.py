"""Pull connectors: an inbound connector that reads from a connected source (docs/adr/0097).

``ingest_connectors`` gains a ``mode``. ``push`` is every row before this
revision: an external system delivers with the connector's key. ``pull`` is
new: Mycelium reads from a remote MCP server the acting person connected
(``mcp_connections``, docs/adr/0095) through a source adapter, on an interval
or on request. A pull connector has no key, so the key columns and the key's
expiry become nullable, and a CHECK keeps a push row exactly as it was.

The sync columns are the shared state the worker dequeues from: a run CLAIMS a
connector by setting ``sync_claimed_until`` (a lease it renews between items)
in a committed transaction before any work, so one run per connector exists
at a time across replicas, and a crashed run is reclaimed when its lease ends.

``ingest_items`` gains ``pull_state`` (what each part of the note was left at,
the fingerprints of what arrived, the audio attachment) and ``recheck_until``
(how long a recording still missing a part is looked at again).

Nothing is backfilled: every existing connector is ``push``.

Revision ID: 0053
Revises: 0052
Create Date: 2026-12-05
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision: str = "0053"
down_revision: str | None = "0052"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "ingest_connectors",
        sa.Column("mode", sa.String(8), nullable=False, server_default=sa.text("'push'")),
    )
    op.add_column("ingest_connectors", sa.Column("adapter", sa.String(32), nullable=True))
    op.add_column(
        "ingest_connectors",
        sa.Column(
            "mcp_connection_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("mcp_connections.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column("ingest_connectors", sa.Column("sync_interval", sa.String(8), nullable=True))
    op.add_column("ingest_connectors", sa.Column("sync_cursor", JSONB, nullable=True))
    for name in (
        "next_sync_at",
        "sync_requested_at",
        "sync_started_at",
        "sync_claimed_until",
        "last_sync_at",
    ):
        op.add_column(
            "ingest_connectors", sa.Column(name, sa.DateTime(timezone=True), nullable=True)
        )
    op.add_column("ingest_connectors", sa.Column("last_sync_outcome", sa.String(16), nullable=True))
    op.add_column("ingest_connectors", sa.Column("last_sync_error", sa.Text(), nullable=True))
    op.add_column("ingest_connectors", sa.Column("last_sync_counts", JSONB, nullable=True))

    op.alter_column("ingest_connectors", "key_public_id", nullable=True)
    op.alter_column("ingest_connectors", "key_hash", nullable=True)
    op.alter_column("ingest_connectors", "expires_at", nullable=True)

    op.create_check_constraint(
        "ck_ingest_connectors_mode",
        "ingest_connectors",
        "mode IN ('push', 'pull')",
    )
    op.create_check_constraint(
        "ck_ingest_connectors_mode_shape",
        "ingest_connectors",
        "(mode = 'push' AND key_hash IS NOT NULL AND key_public_id IS NOT NULL "
        "AND expires_at IS NOT NULL AND adapter IS NULL AND sync_interval IS NULL) "
        "OR (mode = 'pull' AND key_hash IS NULL AND key_public_id IS NULL "
        "AND previous_key_hash IS NULL AND adapter IS NOT NULL AND sync_interval IS NOT NULL)",
    )
    op.create_check_constraint(
        "ck_ingest_connectors_sync_interval",
        "ingest_connectors",
        "sync_interval IS NULL OR sync_interval IN ('manual', 'hourly', 'daily')",
    )
    op.create_check_constraint(
        "ck_ingest_connectors_last_sync_outcome",
        "ingest_connectors",
        "last_sync_outcome IS NULL OR last_sync_outcome IN ('ok', 'partial', 'failed')",
    )
    op.create_index(
        "ix_ingest_connectors_pull_due",
        "ingest_connectors",
        ["next_sync_at"],
        postgresql_where=sa.text("mode = 'pull' AND revoked_at IS NULL"),
    )
    op.create_index(
        "ix_ingest_connectors_mcp_connection_id", "ingest_connectors", ["mcp_connection_id"]
    )

    op.add_column("ingest_items", sa.Column("pull_state", JSONB, nullable=True))
    op.add_column(
        "ingest_items", sa.Column("recheck_until", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("ingest_items", "recheck_until")
    op.drop_column("ingest_items", "pull_state")
    op.drop_index("ix_ingest_connectors_mcp_connection_id", table_name="ingest_connectors")
    op.drop_index("ix_ingest_connectors_pull_due", table_name="ingest_connectors")
    for name in (
        "ck_ingest_connectors_last_sync_outcome",
        "ck_ingest_connectors_sync_interval",
        "ck_ingest_connectors_mode_shape",
        "ck_ingest_connectors_mode",
    ):
        op.drop_constraint(name, "ingest_connectors", type_="check")
    op.execute("DELETE FROM ingest_connectors WHERE mode = 'pull'")
    op.alter_column("ingest_connectors", "expires_at", nullable=False)
    op.alter_column("ingest_connectors", "key_hash", nullable=False)
    op.alter_column("ingest_connectors", "key_public_id", nullable=False)
    for name in (
        "last_sync_counts",
        "last_sync_error",
        "last_sync_outcome",
        "last_sync_at",
        "sync_claimed_until",
        "sync_started_at",
        "sync_requested_at",
        "next_sync_at",
        "sync_cursor",
        "sync_interval",
        "mcp_connection_id",
        "adapter",
        "mode",
    ):
        op.drop_column("ingest_connectors", name)
