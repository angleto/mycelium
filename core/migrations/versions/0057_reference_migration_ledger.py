"""The ledger of the ``@`` migration of references (task 17013870).

``reference_migration_ledger``  one row per body the migration rewrote: which
                                body (``source``, ``doc_id``), the text before
                                and after, how many occurrences it rewrote,
                                and the anchors of the annotations it moved
                                with the text. ``undone_at`` is set when the
                                rewrite of that body is taken back.

The ledger is what makes the rewrite undoable body by body and checkable
afterwards. A note part, a task and an annotation also get a version in
their own history, but a checklist item and the text a suggestion proposes
have none, and an undo has to restore the exact bytes of every one of them,
only when nobody wrote over the rewrite since.

At most one live row per body: rewriting it again needs the earlier rewrite
undone first, and a second run of the migration finds nothing to rewrite.

Row-level security binds a row to its workspace, FORCE, like every table that
holds tenant text.

Nothing is backfilled: the migration has not written before this revision.

Revision ID: 0057
Revises: 0056
Create Date: 2026-12-06
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0057"
down_revision: str | None = "0056"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"

_SOURCES = (
    "note_part",
    "task",
    "comment",
    "suggestion",
    "suggestion_text",
    "checklist",
    "checklist_body",
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "reference_migration_ledger",
        sa.Column("id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("source", sa.String(24), nullable=False),
        sa.Column("doc_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("before", sa.Text(), nullable=False),
        sa.Column("after", sa.Text(), nullable=False),
        sa.Column("edits", sa.Integer(), nullable=False),
        sa.Column("anchors", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column(
            "written_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("undone_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_reference_migration_ledger"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_reference_migration_ledger_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "source IN (" + ", ".join(f"'{s}'" for s in _SOURCES) + ")",
            name="ck_reference_migration_ledger_source",
        ),
        sa.CheckConstraint("edits >= 1", name="ck_reference_migration_ledger_edits_positive"),
        sa.CheckConstraint("before <> after", name="ck_reference_migration_ledger_changed"),
    )
    op.create_index(
        "ix_reference_migration_ledger_org_id", "reference_migration_ledger", ["org_id"]
    )
    op.create_index(
        "uq_reference_migration_ledger_live",
        "reference_migration_ledger",
        ["org_id", "source", "doc_id"],
        unique=True,
        postgresql_where=sa.text("undone_at IS NULL"),
    )
    op.execute("ALTER TABLE reference_migration_ledger ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE reference_migration_ledger FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY p_reference_migration_ledger ON reference_migration_ledger "
        f"USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})"
    )
    create_owner_session_policy(op.get_bind(), "reference_migration_ledger")
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE reference_migration_ledger TO mycelium_app"
    )


def downgrade() -> None:
    op.drop_table("reference_migration_ledger")
