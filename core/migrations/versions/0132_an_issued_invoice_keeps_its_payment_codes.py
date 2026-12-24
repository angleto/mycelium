"""An issued invoice keeps the payment conditions and method it stated (task
77a7b948, docs/adr/0132 point 9).

Where a document had none of its own they were read from its client and its
issuer each time it was drawn, also once issued, so the PDF could contradict
the XML that was filed. From here ``stated_payment_conditions_code`` and
``stated_payment_method_code`` hold what a document that has its date states.

Upgrade, for every document with a ``document_date``:

- the two codes in its frozen XML, which is what was filed, or none if it has
  no payment block, whatever its client and its issuer say today;
- where there is no XML, what it stated cannot be known. Only a document back in
  draft is without one (a rejected one reopened, a dispatch that failed), and
  if it has a payment block it gets the codes the release before would have
  sent again: its own, else its client's, else its issuer's, else TP02 and MP05.

What a person set, the IBAN, ``version``, ``updated_at`` and the XML do not
move. The IBAN needs no filling: the XML has always been written from the
document's own column.

The check keeps the two together and off a draft never issued. A pod of the
release before cannot issue a document after migration 0130, so none is issued
without them.

Downgrade: the two columns go, and nothing else.

Revision ID: 0132
Revises: 0131
Create Date: 2026-12-24
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0132"
down_revision: str | None = "0131"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CHECK = "ck_invoices_stated_payment_codes_when_issued"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    for column in ("stated_payment_conditions_code", "stated_payment_method_code"):
        op.add_column("invoices", sa.Column(column, sa.String(4), nullable=True))
    # Escaped text cannot hold a tag, so the elements found are the document's.
    op.execute(
        "UPDATE invoices i SET stated_payment_conditions_code = d.conditions,"
        " stated_payment_method_code = d.method"
        " FROM (SELECT id,"
        "   substring(xml from '<CondizioniPagamento>(TP[0-9]{2})</CondizioniPagamento>')"
        "     AS conditions,"
        "   substring(xml from '<ModalitaPagamento>(MP[0-9]{2})</ModalitaPagamento>') AS method"
        "   FROM invoices WHERE document_date IS NOT NULL AND xml IS NOT NULL) d"
        " WHERE d.id = i.id AND d.method IS NOT NULL"
    )
    op.execute(
        "UPDATE invoices i SET stated_payment_conditions_code = d.conditions,"
        " stated_payment_method_code = d.method"
        " FROM (SELECT v.id,"
        "     COALESCE(NULLIF(v.payment_conditions_code, ''),"
        "       NULLIF(c.default_payment_conditions_code, ''),"
        "       NULLIF(p.default_payment_conditions_code, ''), 'TP02') AS conditions,"
        "     COALESCE(NULLIF(v.payment_method_code, ''),"
        "       NULLIF(c.default_payment_method_code, ''),"
        "       NULLIF(p.default_payment_method_code, ''), 'MP05') AS method"
        "   FROM invoices v"
        "   LEFT JOIN client_profile c ON c.tag_id = v.client_tag_id"
        "   LEFT JOIN issuer_profiles p ON p.id = v.issuer_profile_id"
        "     OR (v.issuer_profile_id IS NULL AND p.org_id = v.org_id AND p.is_default)"
        "   WHERE v.document_date IS NOT NULL AND v.xml IS NULL"
        "   AND (v.payment_terms_days IS NOT NULL OR v.payment_due_date IS NOT NULL"
        "     OR v.payment_iban <> '' OR v.payment_conditions_code <> ''"
        "     OR v.payment_method_code <> '')) d"
        " WHERE d.id = i.id"
    )
    op.create_check_constraint(
        op.f(_CHECK),
        "invoices",
        "(stated_payment_conditions_code IS NULL) = (stated_payment_method_code IS NULL)"
        " AND (stated_payment_method_code IS NULL OR document_date IS NOT NULL)",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_constraint(op.f(_CHECK), "invoices", type_="check")
    op.drop_column("invoices", "stated_payment_method_code")
    op.drop_column("invoices", "stated_payment_conditions_code")
