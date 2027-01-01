"""Add explicit method source project binding and note delivery roles.

Strictly additive migration so older server images (e.g. 2.8.3) keep running
against this schema without errors.

- ``method_sources``: binds a person (within one workspace) to their source
  project (e.g. ``handbook-blueprint``). Refuses personal workspaces in the
  service layer (ADR-0101 / ADR-0138 decision 8).
- ``method_source_notes``: explicit membership ``(source_id, note_id, role)``
  with ``role IN ('rules', 'stack', 'config')``. Notes without a row are never
  compiled or delivered.

Revision ID: 0144
Revises: 0143
Create Date: 2027-01-01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0144"
down_revision: str | None = "0143"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG = "org_id = (NULLIF(current_setting('app.current_org', true), ''))::uuid"
_PERSON = "person_id = (NULLIF(current_setting('app.current_user', true), ''))::uuid"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "method_sources",
        sa.Column("id", PG_UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("person_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("org_id", "person_id", name="uq_method_sources_org_person"),
        sa.UniqueConstraint("id", "org_id", "person_id", name="uq_method_sources_person"),
        sa.ForeignKeyConstraint(
            ["org_id", "person_id"],
            ["memberships.org_id", "memberships.user_id"],
            ondelete="CASCADE",
            name="fk_method_sources_person_memberships",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"],
            ["tags.id"],
            ondelete="CASCADE",
            name="fk_method_sources_project_id_tags",
        ),
    )

    op.create_table(
        "method_source_notes",
        sa.Column("source_id", PG_UUID(as_uuid=True), primary_key=True),
        sa.Column("note_id", PG_UUID(as_uuid=True), primary_key=True),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("person_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "role IN ('rules', 'stack', 'config')",
            name="ck_method_source_notes_role",
        ),
        sa.ForeignKeyConstraint(
            ["source_id", "org_id", "person_id"],
            ["method_sources.id", "method_sources.org_id", "method_sources.person_id"],
            ondelete="CASCADE",
            name="fk_method_source_notes_source_method_sources",
        ),
        sa.ForeignKeyConstraint(
            ["note_id"],
            ["notes.id"],
            ondelete="CASCADE",
            name="fk_method_source_notes_note_id_notes",
        ),
    )
    op.create_index("ix_method_source_notes_note_id", "method_source_notes", ["note_id"])

    bind = op.get_bind()
    for table in ("method_sources", "method_source_notes"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {table}_own ON {table} "
            f"USING ({_ORG} AND {_PERSON}) WITH CHECK ({_ORG} AND {_PERSON})"
        )
        create_owner_session_policy(bind, table)
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO mycelium_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_table("method_source_notes")
    op.drop_table("method_sources")
