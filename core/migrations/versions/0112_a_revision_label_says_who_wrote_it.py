"""A revision's label says who wrote it (task 160c6565).

``entity_revision.summary`` was written by two hands through one function
and kept no trace of which: the worker job that labelled revisions through a
model (removed in the same task) and a person editing the label in the web
timeline. On 2026-12-21, 14,646 of the 14,650 revisions in production had a
label, almost all of them the model's, shown as if a person had written them
(comment 858c5c07 on the task).

``summary_author`` records it, as a closed type: ``person``, ``model``, or
``system`` (a maintenance script that labels what it changed). It is NULL
exactly when ``summary`` is NULL, which a CHECK holds.

The backfill, and its LIMIT. A label that exists when this runs is
``model``, except the two fixed texts ``migrate_references`` writes, which are
``system``. Nothing recorded who wrote the others, so a label a person wrote
before this migration cannot be told apart from the model's and is marked
``model``; editing it again marks it ``person``. Deleting every existing label
instead was rejected: it would also destroy the ones people wrote, which
cannot be recognised either.

The sealed-row trigger, ``trg_entity_revision_no_update_sealed``, compares a
fixed list of columns and this one is not in it, so the backfill and later
edits pass it.

Revision ID: 0112
Revises: 0111
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ENUM

revision: str = "0112"
down_revision: str | None = "0111"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TYPE = ENUM("person", "model", "system", name="revision_label_author", create_type=False)
# The two labels ``mycelium_core.migrate_references`` writes (task 17013870),
# copied as literals: a migration must not import code that can change.
_SYSTEM_LABELS = (
    "Migrazione: riferimenti riscritti nella forma @ (task 17013870)",
    "Migrazione annullata: riferimenti riportati alla forma di prima (task 17013870)",
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("CREATE TYPE revision_label_author AS ENUM ('person', 'model', 'system')")
    op.add_column("entity_revision", sa.Column("summary_author", _TYPE, nullable=True))
    op.execute(
        sa.text(
            "UPDATE entity_revision SET summary_author = CASE"
            " WHEN summary IN (:a, :b) THEN 'system'::revision_label_author"
            " ELSE 'model'::revision_label_author END"
            " WHERE summary IS NOT NULL"
        ).bindparams(a=_SYSTEM_LABELS[0], b=_SYSTEM_LABELS[1])
    )
    op.create_check_constraint(
        "ck_entity_revision_summary_author",
        "entity_revision",
        "(summary IS NULL) = (summary_author IS NULL)",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_constraint("ck_entity_revision_summary_author", "entity_revision", type_="check")
    op.drop_column("entity_revision", "summary_author")
    op.execute("DROP TYPE revision_label_author")
