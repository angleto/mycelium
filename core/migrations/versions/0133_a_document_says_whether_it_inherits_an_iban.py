"""A document says whether it takes the IBAN of its client or its issuer (task
8c39999b, docs/adr/0132 point 9).

An invoice takes it when it is issued, if it has none of its own. One written
by a payment connector must not: it would state a card charge as a bank
transfer. That was an argument of the call that wrote it and stayed nowhere, so
a person's save of such a draft gave it the IBAN.

Upgrade: ``inherits_payment_iban`` is false for every document a payment
connector wrote, issued or not, the connector purged since or not, and true for
any other. No IBAN, ``version`` or
``updated_at`` moves.

A connector of the release before that writes a draft after this migration
leaves it true: such a draft takes the issuer's IBAN when it is issued.

Downgrade: the column goes, and nothing else.

Revision ID: 0133
Revises: 0132
Create Date: 2026-12-24
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0133"
down_revision: str | None = "0132"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Who wrote the invoice ``i``, by the activity log: it is append-only, and has
#: named the connector since the first document one wrote. The links to the
#: provider's objects (``payment_object_links``) go with a purged connector.
#: A count, for the reason migration 0131 gives.
BY_A_CONNECTOR = (
    "(SELECT count(*) > 0 FROM activity_log d JOIN activity_log c"
    " ON c.org_id = d.org_id AND c.entity = 'payment_connector' AND c.entity_id = d.actor_id"
    " AND c.action = 'create'"
    " WHERE d.org_id = i.org_id AND d.entity = 'invoice' AND d.entity_id = i.id"
    " AND d.action = 'create_draft')"
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "invoices",
        sa.Column("inherits_payment_iban", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.execute(f"UPDATE invoices i SET inherits_payment_iban = false WHERE {BY_A_CONNECTOR}")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("invoices", "inherits_payment_iban")
