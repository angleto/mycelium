"""A handoff records what it was written on (task 28f9bdd6, docs/adr/0126).

``work_handoff_bases``, one row per handoff written by
``work_handoff.write``: the revision of the work note as it stood with the
handoff in it, and the memories the handoff refers to. After a send-back a
new session receives the handoff of the failed round only together with
these, so they have to be known from the write and not guessed at the read.

``note_revision_id`` carries no foreign key: the retention of the revisions
(``entity_revisions.coarsen``) deletes them, and a basis whose revision is
gone must read as recorded and no longer there, not as never recorded.

Handoffs written before this migration have no row, and neither has a part
given the shape of a handoff with the note tools. Nothing is backfilled: what
they were written on is not known.

The application's role inserts and reads these rows, never updates them; they
go with the part.

Revision ID: 0105
Revises: 0104
Create Date: 2026-12-19
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0105"
down_revision: str | None = "0104"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "work_handoff_bases"
_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        _TABLE,
        sa.Column("id", PG_UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "org_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "part_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("note_part.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("note_revision_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column(
            "memory_ids",
            ARRAY(PG_UUID(as_uuid=True)),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("part_id", name=f"uq_{_TABLE}_part_id"),
    )
    op.create_index(f"ix_{_TABLE}_org_id", _TABLE, ["org_id"])
    op.execute(f"ALTER TABLE {_TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{_TABLE} ON {_TABLE} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), _TABLE)
    op.execute(f"GRANT SELECT, INSERT ON TABLE {_TABLE} TO mycelium_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_table(_TABLE)
