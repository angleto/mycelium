"""A note is found by its title (task c0fe1545, docs/adr/0133).

``note_title_index_pointer``
    The search blob of a note's title, one row per note. The title was in no
    blob: only the parts' titles and bodies were indexed.

    No backfill here: the titles written before this revision are indexed by
    the worker, a note per transaction (``note_title_search.run_backfill``),
    because embedding inside a migration would hold its transaction for as
    long as the back-catalogue takes.

Downgrade erases the title blobs, then drops the table. A memory made from a
title and from something else keeps the rest of its provenance and stays.

Revision ID: 0135
Revises: 0134
Create Date: 2026-12-24
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0135"
down_revision: str | None = "0134"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_T = "note_title_index_pointer"
_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"


def upgrade() -> None:
    # The foreign keys lock ``notes`` and ``memory_blobs`` against writers.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        _T,
        sa.Column("note_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("blob_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("note_id", name=f"pk_{_T}"),
        sa.UniqueConstraint("blob_id", name=f"uq_{_T}_blob_id"),
        sa.ForeignKeyConstraint(
            ["note_id"], ["notes.id"], ondelete="CASCADE", name=f"fk_{_T}_note_id_notes"
        ),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            ondelete="CASCADE",
            name=f"fk_{_T}_org_id_organizations",
        ),
        sa.ForeignKeyConstraint(
            ["blob_id", "org_id"],
            ["memory_blobs.id", "memory_blobs.org_id"],
            ondelete="CASCADE",
            name=f"fk_{_T}_blob_id_memory_blobs",
        ),
    )
    op.create_index(f"ix_{_T}_org_id", _T, ["org_id"])
    op.execute(f"ALTER TABLE {_T} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_T} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{_T} ON {_T} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), _T)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {_T} TO mycelium_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    # The blobs go with their provenance: dropping the pointers alone would
    # leave them retrievable and owned by nothing. Only those that name no
    # other source: a memory consolidated from a title names its note too.
    op.execute(
        "DELETE FROM memory_blobs b USING blob_sources s "
        "WHERE s.blob_id = b.id AND s.org_id = b.org_id AND s.source_kind = 'note_title' "
        "AND NOT EXISTS (SELECT 1 FROM blob_sources o WHERE o.blob_id = b.id "
        "AND o.org_id = b.org_id AND o.source_kind <> 'note_title')"
    )
    op.execute("DELETE FROM blob_sources WHERE source_kind = 'note_title'")
    op.drop_table(_T)
