"""A comment makes its task or its note findable (task 5b1d64f0,
docs/adr/0120).

``comment_index_pointer``
    The set of search blobs of one comment (an annotation of a task or of a
    note part), one row per chunk, in the shape of ``note_part_index_pointer``:
    the comment is chunked like a part, because a work-diary entry can be as
    long as one. Each row names what the comment belongs to, the task, or the
    note and the part, so that a hit resolves to it at search time and the
    parent's tag sync and rescope can reach its comments' blobs.

    Exactly one parent: a task (``task_id``), or a note part (``part_id``
    with its ``note_id``). The CHECK holds it.

    No backfill here: the comments written before this revision are indexed
    by the worker, a comment per transaction (``comment_search.run_backfill``),
    because embedding inside a migration would hold its transaction for as
    long as the back-catalogue takes.

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0092"
down_revision: str | None = "0091"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_T = "comment_index_pointer"
_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"


def upgrade() -> None:
    op.create_table(
        _T,
        sa.Column("comment_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("blob_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("task_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("note_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("part_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("comment_id", "chunk_index", name=f"pk_{_T}"),
        sa.UniqueConstraint("blob_id", name=f"uq_{_T}_blob_id"),
        sa.ForeignKeyConstraint(
            ["comment_id"], ["comments.id"], ondelete="CASCADE", name=f"fk_{_T}_comment_id_comments"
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
        sa.ForeignKeyConstraint(
            ["task_id"], ["tasks.id"], ondelete="CASCADE", name=f"fk_{_T}_task_id_tasks"
        ),
        sa.ForeignKeyConstraint(
            ["note_id"], ["notes.id"], ondelete="CASCADE", name=f"fk_{_T}_note_id_notes"
        ),
        sa.ForeignKeyConstraint(
            ["part_id"], ["note_part.id"], ondelete="CASCADE", name=f"fk_{_T}_part_id_note_part"
        ),
        sa.CheckConstraint(
            "(task_id IS NOT NULL AND note_id IS NULL AND part_id IS NULL) "
            "OR (task_id IS NULL AND note_id IS NOT NULL AND part_id IS NOT NULL)",
            name=f"ck_{_T}_one_parent",
        ),
    )
    op.create_index(f"ix_{_T}_org_id", _T, ["org_id"])
    op.create_index(
        f"ix_{_T}_task_id", _T, ["task_id"], postgresql_where=sa.text("task_id IS NOT NULL")
    )
    op.create_index(
        f"ix_{_T}_note_id", _T, ["note_id"], postgresql_where=sa.text("note_id IS NOT NULL")
    )
    op.create_index(
        f"ix_{_T}_part_id", _T, ["part_id"], postgresql_where=sa.text("part_id IS NOT NULL")
    )
    op.execute(f"ALTER TABLE {_T} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_T} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{_T} ON {_T} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), _T)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {_T} TO mycelium_app")


def downgrade() -> None:
    # The blobs go with their provenance: dropping the pointers alone would
    # leave them retrievable and owned by nothing.
    op.execute(
        "DELETE FROM memory_blobs b USING blob_sources s "
        "WHERE s.blob_id = b.id AND s.org_id = b.org_id AND s.source_kind = 'comment'"
    )
    op.drop_table(_T)
