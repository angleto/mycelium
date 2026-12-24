"""An issuer has a time zone, and an invoice keeps the date it was issued on
(task b710ca8b, docs/adr/0132).

The date of a document was computed from ``issued_at`` each time it was
needed, in UTC. It becomes the calendar date in the issuer's zone, and a
document already issued must not move with the rule: one issued at 00:30 in
Rome was filed with the date of the day before, and that is its date.

Upgrade:

* ``issuer_profiles.timezone``, ``Europe/Rome`` for an issuer whose fiscal
  country is Italy and ``UTC`` for any other, as a profile created without
  one gets (``issuer_calendar.default_timezone``);
* ``invoices.document_date``, filled for every document with an
  ``issued_at``: the ``Data`` of the frozen XML where there is one, which is
  what was filed, and otherwise the UTC date of ``issued_at``, which is what
  the XML was built from (a scarto reopened, or a dispatch that failed, holds
  no XML and is sent again under the same date). ``year``, ``number``,
  ``issued_at``, ``version`` and ``updated_at`` are not touched, so no
  document moves in the integrators' change feed;
* a check that the two are set together. Code of the release before, still
  running after this migration, is refused when it issues a document without
  its date, rather than leaving one whose date nobody recorded.

Downgrade: both columns go. The date of a document issued meanwhile is lost
from the row and stays in its frozen XML.

Revision ID: 0130
Revises: 0128
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0130"
# 0125 to 0127 and 0129 were taken by work on other branches when this was
# written: whoever merges second chains on the head it finds.
down_revision: str | None = "0128"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The document's own ``Data``: the one of DatiGeneraliDocumento, not the one
#: a credit note cites under DatiFattureCollegate, which comes after it.
_FILED_DATE = (
    r"substring(xml from '<DatiGeneraliDocumento>.*?<Data>(\d{4}-\d{2}-\d{2})</Data>')::date"
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "issuer_profiles",
        sa.Column("timezone", sa.String(64), nullable=False, server_default="Europe/Rome"),
    )
    op.execute("UPDATE issuer_profiles SET timezone = 'UTC' WHERE upper(country_code) <> 'IT'")
    op.add_column("invoices", sa.Column("document_date", sa.Date(), nullable=True))
    op.execute(
        "UPDATE invoices SET document_date ="
        f" COALESCE({_FILED_DATE}, (issued_at AT TIME ZONE 'UTC')::date)"
        " WHERE issued_at IS NOT NULL"
    )
    op.create_check_constraint(
        op.f("ck_invoices_document_date_when_issued"),
        "invoices",
        "(issued_at IS NULL) = (document_date IS NULL)",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_constraint(op.f("ck_invoices_document_date_when_issued"), "invoices", type_="check")
    op.drop_column("invoices", "document_date")
    op.drop_column("issuer_profiles", "timezone")
