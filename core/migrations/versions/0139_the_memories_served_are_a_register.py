"""What a memory was served and used for is a register, not a counter on it
(task 23608528, docs/adr/0135).

Every search added one to a counter on each blob it returned, and set its
last access. The count said nothing about use, named nobody and no search,
and made every read a write on the rows it read. It fed one derived value,
the hot/warm/cold tier, which no search and no ranking reads.

- ``memory_exposure`` holds one row for each memory a call gave, for each one
  asked for by its id and for each text that cites one: identifiers, numbers
  and an instant, never a text.
- ``access_count``, ``access_score``, ``last_accessed_at`` and ``tier`` leave
  ``memory_blobs``. A counter cannot be turned into rows of the register: it
  does not say when, by whom or in what order. The way back restores the
  columns with their defaults, not their values.
- A citation names a memory too: ``body_reference`` admits it as a target.

Revision ID: 0139
Revises: 0138
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0139"
down_revision: str | None = "0138"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_T = "memory_exposure"
_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"
_COUNTERS = ("access_count", "access_score", "last_accessed_at", "tier")
_NAMES = ("worker_id", "task_id", "lease_id")


def _uuid(name: str, *, nullable: bool = True) -> sa.Column[object]:
    return sa.Column(name, PG_UUID(as_uuid=True), nullable=nullable)


def _targets(*kinds: str) -> None:
    listed = ", ".join(f"'{k}'" for k in kinds)
    op.drop_constraint("ck_body_reference_target_kind", "body_reference", type_="check")
    op.create_check_constraint(
        "ck_body_reference_target_kind",
        "body_reference",
        f"target_kind IS NULL OR target_kind IN ({listed})",
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        _T,
        sa.Column(
            "id",
            PG_UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        _uuid("org_id", nullable=False),
        _uuid("blob_id", nullable=False),
        sa.Column(
            "at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("event", sa.String(8), nullable=False),
        _uuid("call_id"),
        sa.Column("rank", sa.Integer(), nullable=True),
        sa.Column("surface", sa.String(24), nullable=True),
        sa.Column("probability", sa.Numeric(7, 6), nullable=True),
        sa.Column("source_kind", sa.String(16), nullable=True),
        _uuid("source_id"),
        *(_uuid(name) for name in _NAMES),
        sa.PrimaryKeyConstraint("id", name=f"pk_{_T}"),
        sa.CheckConstraint("event IN ('served', 'opened', 'cited')", name=f"ck_{_T}_event"),
        sa.CheckConstraint(
            "(event = 'served') = (call_id IS NOT NULL AND rank IS NOT NULL"
            " AND surface IS NOT NULL AND probability IS NOT NULL)",
            name=f"ck_{_T}_served",
        ),
        sa.CheckConstraint(
            "(event = 'cited') = (source_kind IS NOT NULL AND source_id IS NOT NULL)",
            name=f"ck_{_T}_cited",
        ),
        sa.CheckConstraint("probability > 0 AND probability <= 1", name=f"ck_{_T}_probability"),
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
        *(
            sa.ForeignKeyConstraint(
                [name], [f"{table}.id"], ondelete="SET NULL", name=f"fk_{_T}_{name}_{table}"
            )
            for name, table in zip(_NAMES, ("agent_workers", "tasks", "task_leases"), strict=True)
        ),
    )
    op.create_index(f"ix_{_T}_org_at", _T, ["org_id", "at", "id"])
    op.create_index(f"ix_{_T}_blob_id", _T, ["blob_id"])
    op.create_index(
        f"uq_{_T}_citation",
        _T,
        ["blob_id", "source_kind", "source_id"],
        unique=True,
        postgresql_where=sa.text("event = 'cited'"),
    )
    for name in _NAMES:
        op.create_index(
            f"ix_{_T}_{name}", _T, [name], postgresql_where=sa.text(f"{name} IS NOT NULL")
        )
    op.execute(f"ALTER TABLE {_T} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_T} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{_T} ON {_T} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), _T)
    # No UPDATE: a row says what happened. The foreign keys' SET NULL runs as
    # the owner.
    op.execute(f"GRANT SELECT, INSERT, DELETE ON TABLE {_T} TO mycelium_app")
    for name in _COUNTERS:
        op.drop_column("memory_blobs", name)
    _targets("note", "task", "tag", "memory")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    # The occurrences stay, as ones that name nothing: the older code reads
    # their token again.
    op.execute(
        "UPDATE body_reference SET status = 'dangling', target_kind = NULL, target_id = NULL"
        " WHERE target_kind = 'memory'"
    )
    _targets("note", "task", "tag")
    op.add_column(
        "memory_blobs", sa.Column("tier", sa.String(8), server_default="hot", nullable=False)
    )
    op.add_column(
        "memory_blobs",
        sa.Column("access_count", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column(
        "memory_blobs", sa.Column("last_accessed_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "memory_blobs",
        sa.Column("access_score", sa.Numeric(12, 6), server_default="0", nullable=False),
    )
    op.drop_table(_T)
