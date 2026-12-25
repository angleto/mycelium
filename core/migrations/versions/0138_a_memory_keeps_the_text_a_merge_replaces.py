"""A memory keeps the text a merge replaces (task 5e0b8329, docs/adr/0123).

A write that repeats a memory updates it. The text it replaced, who wrote it
and when were lost, and the memory went on naming its first writer.

``memory_blob_revision``
    One row per text a merge replaced: the text, who wrote it (identity,
    working session, model), when it was written and when it was replaced,
    how close the new text was, and what the memory cited while it said it.
    It goes with its memory (``blob_id``), with the person who wrote it
    (``person_id``, set only when the writer is a person: the text of an
    assistant that is deleted stays, unsigned), and with any source it
    names (``memory.erase_citations``).

``memory_blobs.text_written_by``, ``text_worker_id``, ``text_model_id``,
``text_written_at``
    Who wrote the text that is there now. ``created_by`` and ``created_at``
    keep saying who began the memory, and when. A working session is named
    without a foreign key, as on ``activity_log``. Null ``text_written_at``: a
    row older than this revision that no merge touched, or an index blob;
    its text is the one it was created with.

The memories merged before this revision lost their texts for good. What the
activity log still says of the last merge, when and in which working session,
is written on them; its writer is left unknown, since the log names an account
and not the identity that wrote.

Downgrade drops the replaced texts.

Revision ID: 0138
Revises: 0137
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0138"
down_revision: str | None = "0137"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_T = "memory_blob_revision"
_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"

_LAST_MERGE = """
UPDATE memory_blobs b
SET text_written_at = m.ts,
    text_worker_id = m.worker_id
FROM (
    SELECT DISTINCT ON (org_id, entity_id) org_id, entity_id, ts, worker_id
    FROM activity_log
    WHERE entity = 'memory_blob' AND action = 'deduplicate' AND entity_id IS NOT NULL
    ORDER BY org_id, entity_id, ts DESC
) m
WHERE b.org_id = m.org_id AND b.id = m.entity_id
"""


def upgrade() -> None:
    # The columns and the foreign keys lock ``memory_blobs`` against writers.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "memory_blobs", sa.Column("text_written_by", PG_UUID(as_uuid=True), nullable=True)
    )
    op.add_column("memory_blobs", sa.Column("text_worker_id", PG_UUID(as_uuid=True), nullable=True))
    op.add_column("memory_blobs", sa.Column("text_model_id", sa.String(128), nullable=True))
    op.add_column(
        "memory_blobs", sa.Column("text_written_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_foreign_key(
        "fk_memory_blobs_text_written_by_identities",
        "memory_blobs",
        "identities",
        ["text_written_by"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_table(
        _T,
        sa.Column(
            "id",
            PG_UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("blob_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("written_by", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("person_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("worker_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("origin_model_id", sa.String(128), nullable=True),
        sa.Column("written_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("replaced_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("similarity", sa.Numeric(5, 4), nullable=True),
        sa.Column("sources", ARRAY(sa.Text()), server_default=sa.text("'{}'"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=f"pk_{_T}"),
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
            ["written_by"],
            ["identities.id"],
            ondelete="SET NULL",
            name=f"fk_{_T}_written_by_identities",
        ),
        sa.ForeignKeyConstraint(
            ["person_id"],
            ["identities.id"],
            ondelete="CASCADE",
            name=f"fk_{_T}_person_id_identities",
        ),
    )
    op.create_index(f"ix_{_T}_org_id", _T, ["org_id"])
    op.create_index(f"ix_{_T}_blob_id", _T, ["blob_id", "replaced_at"])
    op.create_index(
        f"ix_{_T}_person_id",
        _T,
        ["person_id"],
        postgresql_where=sa.text("person_id IS NOT NULL"),
    )
    op.create_index(f"ix_{_T}_sources", _T, ["sources"], postgresql_using="gin")
    op.execute(f"ALTER TABLE {_T} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_T} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{_T} ON {_T} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), _T)
    # No UPDATE: a replaced text is history, erased or read, never rewritten.
    # The foreign keys' SET NULL runs as the owner.
    op.execute(f"GRANT SELECT, INSERT, DELETE ON TABLE {_T} TO mycelium_app")
    op.execute(_LAST_MERGE)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_table(_T)
    op.drop_constraint(
        "fk_memory_blobs_text_written_by_identities", "memory_blobs", type_="foreignkey"
    )
    for column in ("text_written_at", "text_model_id", "text_worker_id", "text_written_by"):
        op.drop_column("memory_blobs", column)
