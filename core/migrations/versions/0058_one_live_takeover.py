"""A push connector is taken over by one live pull connector at most.

``uq_ingest_connectors_live_takeover``: a partial unique index on
``takes_over_connector_id`` over the rows that are not revoked. Two live pull
connectors naming the same push connector would each bind the notes it
delivered to their own recordings, and both would read those notes as theirs
(docs/adr/0097, decision 9). A revoked pull connector no longer syncs, so it
does not hold the slot.

The index is built plainly rather than CONCURRENTLY: the table holds a few
rows per person and the build takes the same lock as the 0054 column did.

Revision ID: 0058
Revises: 0057
Create Date: 2026-12-06
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0058"
down_revision: str | None = "0057"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_index(
        "uq_ingest_connectors_live_takeover",
        "ingest_connectors",
        ["takes_over_connector_id"],
        unique=True,
        postgresql_where=sa.text("takes_over_connector_id IS NOT NULL AND revoked_at IS NULL"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_index("uq_ingest_connectors_live_takeover", table_name="ingest_connectors")
