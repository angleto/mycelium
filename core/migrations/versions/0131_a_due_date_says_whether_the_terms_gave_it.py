"""A due date says whether the payment terms gave it (task 2a31548a,
docs/adr/0132 point 7).

Saving a draft wrote today plus the terms into ``payment_due_date`` when it
was empty, and nothing told that date from one the person had chosen. From
here ``payment_due_date_from_terms`` does. While it is true and the document
has never been issued the column is empty, and the date is counted when the
document is issued.

Upgrade: true only for a draft never issued, with no due date and not written
by a payment connector, which leaves the date out on purpose. Every date
already there stays, as a chosen one. The one a draft was filled with cannot
be told from the others: the audit row of an edit names no field, and the web
sent the filled date back as an explicit one at the next save. No date, no
``version`` and no ``updated_at`` moves.

The check refuses a computed date stored on a draft never issued. It is what
the release before writes, if it is still running after this migration: the
edit is refused, rather than taken for a date to be counted again at issue.

Downgrade: the column goes, the dates stay.

Revision ID: 0131
Revises: 0130
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0131"
down_revision: str | None = "0130"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    # Added false, which is right for every document already issued, and only
    # then given the default of the drafts to come.
    op.add_column(
        "invoices",
        sa.Column(
            "payment_due_date_from_terms",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.execute(
        "UPDATE invoices i SET payment_due_date_from_terms = true"
        " WHERE i.document_date IS NULL AND i.payment_due_date IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM payment_object_links l WHERE l.invoice_id = i.id)"
    )
    op.alter_column("invoices", "payment_due_date_from_terms", server_default=sa.true())
    op.create_check_constraint(
        op.f("ck_invoices_due_date_from_terms_at_issue"),
        "invoices",
        "NOT payment_due_date_from_terms OR payment_due_date IS NULL OR document_date IS NOT NULL",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_constraint(op.f("ck_invoices_due_date_from_terms_at_issue"), "invoices", type_="check")
    op.drop_column("invoices", "payment_due_date_from_terms")
