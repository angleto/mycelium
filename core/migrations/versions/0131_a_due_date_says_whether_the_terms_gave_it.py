"""A due date says whether the payment terms gave it, and an issued invoice
which days it states (task 2a31548a, docs/adr/0132 points 7 and 8).

Saving a draft wrote today plus the terms into ``payment_due_date`` when it
was empty, and nothing told that date from one the person had chosen. From
here ``payment_due_date_from_terms`` does. While it is true and the document
has never been issued the column is empty, and the date is counted when the
document is issued.

Upgrade: true only for a draft never issued, with no due date and not written
by a payment connector, purged since or not, which leaves the date out on
purpose. Every date
already there stays, as a chosen one. The one a draft was filled with cannot
be told from the others: the audit row of an edit names no field, and the web
sent the filled date back as an explicit one at the next save. No date, no
``version`` and no ``updated_at`` moves.

``stated_terms_days`` is what an issued document says of its payment terms. A
due date set by hand is stated without them from here on, and a document
issued before may have stated both: what it stated must not change with the
rule. Upgrade, for every document with a ``document_date``:

- the days in its frozen XML, which is what was filed, or none if it has none,
  whatever the terms of its client and its issuer are today;
- where there is no XML, the days it stated cannot be known. Only a document
  back in draft is without one (a rejected one reopened, a dispatch that
  failed), and it gets the days the release before would have sent again: its own, else, if it has a
  payment block, its client's, else its issuer's.

``payment_terms_days`` takes the same days where it was empty: on a document
that has its date it is the record of its terms, and empty means it had none.
It changes nothing the document says, those days being the ones it stated.

The first check refuses a computed date stored on a draft never issued. It is what
the release before writes, if it is still running after this migration: the
edit is refused, rather than taken for a date to be counted again at issue.

A pod of the release before that issues a document after this migration files
the right XML and records no days, so the PDF of that document lacks them.

Downgrade: the two columns go. The dates stay, and so do the days recorded.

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

#: Who wrote the invoice ``i``, by the activity log: it is append-only, and has
#: named the connector since the first document one wrote. The links to the
#: provider's objects (``payment_object_links``) go with a purged connector.
#: A count, which is two index probes for each invoice. NOT EXISTS can become a
#: join that reads every connector's document again for each draft: 24 s against
#: 0.9 s on 10,000 of each and a log of a million rows.
BY_A_CONNECTOR = (
    "(SELECT count(*) > 0 FROM activity_log d JOIN activity_log c"
    " ON c.org_id = d.org_id AND c.entity = 'payment_connector' AND c.entity_id = d.actor_id"
    " AND c.action = 'create'"
    " WHERE d.org_id = i.org_id AND d.entity = 'invoice' AND d.entity_id = i.id"
    " AND d.action = 'create_draft')"
)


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
        f" AND NOT {BY_A_CONNECTOR}"
    )
    op.alter_column("invoices", "payment_due_date_from_terms", server_default=sa.true())
    op.create_check_constraint(
        op.f("ck_invoices_due_date_from_terms_at_issue"),
        "invoices",
        "NOT payment_due_date_from_terms OR payment_due_date IS NULL OR document_date IS NOT NULL",
    )

    op.add_column("invoices", sa.Column("stated_terms_days", sa.Integer(), nullable=True))
    # Escaped text cannot hold a tag, so the element found is the document's.
    op.execute(
        "UPDATE invoices i SET stated_terms_days = d.days,"
        " payment_terms_days = COALESCE(i.payment_terms_days, d.days)"
        " FROM (SELECT id, substring("
        r"   xml from '<GiorniTerminiPagamento>(\d+)</GiorniTerminiPagamento>')::integer AS days"
        "   FROM invoices WHERE document_date IS NOT NULL AND xml IS NOT NULL) d"
        " WHERE d.id = i.id AND d.days IS NOT NULL"
    )
    op.execute(
        "UPDATE invoices i SET stated_terms_days = d.days, payment_terms_days = d.days"
        " FROM (SELECT v.id, COALESCE("
        "     v.payment_terms_days,"
        "     (SELECT c.default_payment_terms_days FROM client_profile c"
        "       WHERE c.tag_id = v.client_tag_id),"
        "     (SELECT p.default_payment_terms_days FROM issuer_profiles p"
        "       WHERE p.id = v.issuer_profile_id"
        "       OR (v.issuer_profile_id IS NULL AND p.org_id = v.org_id AND p.is_default))"
        "   ) AS days FROM invoices v"
        "   WHERE v.document_date IS NOT NULL AND v.xml IS NULL"
        "   AND (v.payment_terms_days IS NOT NULL OR v.payment_due_date IS NOT NULL"
        "     OR v.payment_iban <> '' OR v.payment_conditions_code <> ''"
        "     OR v.payment_method_code <> '')) d"
        " WHERE d.id = i.id AND d.days IS NOT NULL"
    )
    op.create_check_constraint(
        op.f("ck_invoices_stated_terms_days_when_issued"),
        "invoices",
        "stated_terms_days IS NULL OR document_date IS NOT NULL",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_constraint(op.f("ck_invoices_stated_terms_days_when_issued"), "invoices", type_="check")
    op.drop_column("invoices", "stated_terms_days")
    op.drop_constraint(op.f("ck_invoices_due_date_from_terms_at_issue"), "invoices", type_="check")
    op.drop_column("invoices", "payment_due_date_from_terms")
