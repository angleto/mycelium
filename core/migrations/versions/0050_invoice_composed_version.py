"""The version a payment connector left a document at (docs/adr/0093).

``invoices.composed_version``  the ``version`` after the connector's own last
                     write to the document; NULL for a document no connector
                     composed, which is every row a person made. Discarding a
                     shadow run, or recomposing an event, deletes a document
                     only while ``version`` still equals it, so an edit by a
                     person survives.

BACKFILL. A draft a connector claimed (shadow or live) gets
``composed_version = version``: it stays discardable and recomposable, as it
was before this revision. An edit a person made to one of them before this
revision cannot be told apart and is not protected; nothing recorded it.
Every other row stays NULL, and a NULL is read as "changed": the discard and
the recompose keep such a document rather than guess.

Revision ID: 0050
Revises: 0049
Create Date: 2026-12-04
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0050"
down_revision: str | None = "0049"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


BACKFILL_SQL = """
UPDATE invoices AS i
   SET composed_version = i.version
 WHERE i.state = 'draft'
   AND EXISTS (SELECT 1 FROM payment_object_links l WHERE l.invoice_id = i.id)
"""


def upgrade() -> None:
    op.add_column("invoices", sa.Column("composed_version", sa.BigInteger(), nullable=True))
    op.execute(BACKFILL_SQL)


def downgrade() -> None:
    op.drop_column("invoices", "composed_version")
