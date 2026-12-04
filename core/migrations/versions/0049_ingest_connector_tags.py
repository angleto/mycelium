"""Tags an inbound connector puts on what it creates (docs/adr/0092).

``ingest_connector_tags``  one row per (connector, role, tag). ``role`` is
                     ``default`` (on every note or task the connector creates)
                     or ``unplaced`` (in addition, when the delivery named no
                     project). Only generic tags belong here, which the service
                     checks: a project or a client has its own field, and a
                     project tag in this list would move items past the
                     project rule. A join table rather than a ``uuid[]`` on the
                     connector so the database keeps it honest: a deleted tag
                     leaves the configuration by the cascade instead of
                     lingering as an id nobody can resolve. The connector's own
                     ``version`` covers edits to it, so the rows carry none.
                     FORCE row-level security.

Nothing is backfilled: no connector had tags before this revision.

Revision ID: 0049
Revises: 0048
Create Date: 2026-12-04
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0049"
down_revision: str | None = "0048"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "ingest_connector_tags",
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("connector_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("tag_id", PG_UUID(as_uuid=True), nullable=False),
        sa.PrimaryKeyConstraint("connector_id", "role", "tag_id", name="pk_ingest_connector_tags"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_ingest_connector_tags_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["connector_id"],
            ["ingest_connectors.id"],
            name="fk_ingest_connector_tags_connector_id_ingest_connectors",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tag_id"],
            ["tags.id"],
            name="fk_ingest_connector_tags_tag_id_tags",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint("role IN ('default', 'unplaced')", name="ck_ingest_connector_tags_role"),
    )
    # The cascade from tags looks rows up by tag; without it a tag deletion
    # scans the table.
    op.create_index("ix_ingest_connector_tags_tag_id", "ingest_connector_tags", ["tag_id"])
    op.create_index("ix_ingest_connector_tags_org_id", "ingest_connector_tags", ["org_id"])
    op.execute("ALTER TABLE ingest_connector_tags ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE ingest_connector_tags FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY p_ingest_connector_tags ON ingest_connector_tags USING ({_ORG_PRED}) "
        f"WITH CHECK ({_ORG_PRED})"
    )
    create_owner_session_policy(op.get_bind(), "ingest_connector_tags")
    op.execute("GRANT SELECT, INSERT, DELETE ON TABLE ingest_connector_tags TO mycelium_app")


def downgrade() -> None:
    op.drop_table("ingest_connector_tags")
