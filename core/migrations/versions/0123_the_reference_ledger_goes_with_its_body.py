"""The ledger of the ``@`` migration goes with the body it copies (task
ef7d062d, docs/adr/0106 point 12).

``reference_migration_ledger`` keeps, for every body the migration of
references rewrote (task 17013870), the whole text before and after, so the
rewrite can be taken back body by body: a checklist item and the text a
suggestion proposes have no history of their own, and the undo restores the
exact bytes. It named the body by a polymorphic ``doc_id`` with no foreign
key, so a body that went (a note erased, a part deleted for good, a comment
deleted) left its text in the ledger, where no erasure looked: the fifth
check of task ef7d062d measured a source's and a distillation's words there
after the source was erased.

The body is now named by one of four columns, each a foreign key that
deletes the row with its body: ``note_part_id``, ``task_id``,
``annotation_id`` (a comment or a suggestion, its body or its proposed
text), ``checklist_item_id``. Exactly one is set, and it is the one
``source`` says. The undo needs the body to exist (it refuses a body that is
gone), so a row whose body went had no use left; and a row is not something
an erasure has to remember: every way a body leaves the database, today's
and next year's, takes the row with it. A task that becomes a tombstone
stays, so the erasure deletes its rows itself.

A part moved to the bin leaves ``note_part`` (``note_part_trash`` is
another table, with the same id), so its row goes then, and the undo of
that part, once restored, is refused as never rewritten. That is the cost
of a key the database follows; the alternative, a key every deletion path
and the erasure must remember, is the one that failed.

Upgrade: rows whose body is no longer in its table are deleted, and counted
in the log. Downgrade: ``doc_id`` comes back from the four columns; the rows
the upgrade deleted do not.

Revision ID: 0123
Revises: 0122
Create Date: 2026-12-22
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision: str = "0123"
down_revision: str | None = "0122"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_T = "reference_migration_ledger"

# (column, table it names, the sources it holds)
_DOCS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("note_part_id", "note_part", ("note_part",)),
    ("task_id", "tasks", ("task",)),
    ("annotation_id", "comments", ("comment", "suggestion", "suggestion_text")),
    ("checklist_item_id", "task_checklist_items", ("checklist", "checklist_body")),
)
_DOC = "coalesce(note_part_id, task_id, annotation_id, checklist_item_id)"


def _in(sources: tuple[str, ...]) -> str:
    return "source IN (" + ", ".join(f"'{s}'" for s in sources) + ")"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    for column, table, sources in _DOCS:
        op.add_column(_T, sa.Column(column, PG_UUID(as_uuid=True), nullable=True))
        op.create_foreign_key(f"fk_{_T}_{column}", _T, table, [column], ["id"], ondelete="CASCADE")
        op.create_index(f"ix_{_T}_{column}", _T, [column])
        op.execute(
            f"UPDATE {_T} r SET {column} = r.doc_id WHERE r.{_in(sources)}"
            f" AND EXISTS (SELECT 1 FROM {table} d WHERE d.id = r.doc_id)"
        )
    gone = op.get_bind().execute(sa.text(f"DELETE FROM {_T} WHERE {_DOC} IS NULL")).rowcount
    logging.getLogger("alembic.runtime.migration").info(
        "0123: %s ledger row(s) deleted: their body is no longer in its table", gone
    )
    op.drop_index("uq_reference_migration_ledger_live", table_name=_T)
    op.drop_column(_T, "doc_id")
    op.create_check_constraint(
        f"ck_{_T}_one_body",
        _T,
        "num_nonnulls(note_part_id, task_id, annotation_id, checklist_item_id) = 1",
    )
    for column, _table, sources in _DOCS:
        op.create_check_constraint(
            f"ck_{_T}_{column}_source", _T, f"({_in(sources)}) = ({column} IS NOT NULL)"
        )
    op.create_index(
        "uq_reference_migration_ledger_live",
        _T,
        ["org_id", "source", sa.text(_DOC)],
        unique=True,
        postgresql_where=sa.text("undone_at IS NULL"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_index("uq_reference_migration_ledger_live", table_name=_T)
    op.add_column(_T, sa.Column("doc_id", PG_UUID(as_uuid=True), nullable=True))
    op.execute(f"UPDATE {_T} SET doc_id = {_DOC}")
    op.alter_column(_T, "doc_id", nullable=False)
    op.drop_constraint(f"ck_{_T}_one_body", _T, type_="check")
    for column, _table, _sources in _DOCS:
        op.drop_constraint(f"ck_{_T}_{column}_source", _T, type_="check")
        op.drop_index(f"ix_{_T}_{column}", table_name=_T)
        op.drop_constraint(f"fk_{_T}_{column}", _T, type_="foreignkey")
        op.drop_column(_T, column)
    op.create_index(
        "uq_reference_migration_ledger_live",
        _T,
        ["org_id", "source", "doc_id"],
        unique=True,
        postgresql_where=sa.text("undone_at IS NULL"),
    )
