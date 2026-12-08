"""Accesses to a memory blob leave the search transaction (task d997654d,
docs/adr/0110).

``memory_blob_accesses``
    One row per blob a search returned, appended by the read path and moved
    into ``memory_blobs.access_count`` / ``access_score`` /
    ``last_accessed_at`` by a single writer (``services.memory_access.fold``).
    Before this revision every search updated those columns itself, holding
    a row lock on each hit until it committed, and two searches whose hits
    overlapped in different orders deadlocked. No foreign key to the blob:
    checking it would lock the blob row from the read path again. Row-level
    security binds a row to its workspace, FORCE, like every table of tenant
    data. Nothing to backfill: the counters already folded stay where they
    are.

Revision ID: 0069
Revises: 0063
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0069"
down_revision: str | None = "0063"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"

_T = "memory_blob_accesses"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        _T,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("blob_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column(
            "accessed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id", name=f"pk_{_T}"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=f"fk_{_T}_org_id_organizations",
            ondelete="CASCADE",
        ),
    )
    op.create_index(f"ix_{_T}_org_id", _T, ["org_id"])
    op.create_index(f"ix_{_T}_org_blob", _T, ["org_id", "blob_id"])
    op.execute(f"ALTER TABLE {_T} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_T} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{_T} ON {_T} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), _T)
    # No UPDATE: a recorded access is folded (deleted) or dropped, never edited.
    op.execute(f"GRANT SELECT, INSERT, DELETE ON TABLE {_T} TO mycelium_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    # Fold what is still pending, so going back loses no access.
    op.execute(
        f"""
        UPDATE memory_blobs b
           SET access_count = b.access_count + p.n,
               access_score = b.access_score + p.n,
               last_accessed_at = GREATEST(b.last_accessed_at, p.last)
          FROM (SELECT org_id, blob_id, count(*) AS n, max(accessed_at) AS last
                  FROM {_T} GROUP BY org_id, blob_id) p
         WHERE b.org_id = p.org_id AND b.id = p.blob_id
        """
    )
    op.drop_table(_T)
