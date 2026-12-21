"""A notification is sent outside any database transaction (task ed06b8ef).

``notifications.dispatch_pending`` used to read the due rows, send each one
and record the outcome in the caller's transaction. A send waits on the
network: on 15 December 2026 the SMTP connect from the worker took 136 s
to time out (the provider's port 587 is dropped on egress), and the
transaction that had read ``tasks`` and ``notification_prefs`` sat idle
for that long. The 2.6.11 migration lost its lock race to it twice.

The dispatcher now claims due rows in one short transaction, sends with no
transaction open, and records the outcomes in another. ``claimed_at`` is
the claim: a pending row claimed less than the lease ago belongs to the
dispatcher that claimed it, and is skipped by every other. A dispatcher
that dies between the claim and the record leaves its rows claimed; once
the lease has run out they are due again, so such a row can be sent twice
(at least once, never lost). The lease and the send deadline are in
``services/notifications.py``.

The row's status stays ``pending`` while it is claimed: it has not been
sent, and no reader of the status has to learn a new value.

Revision ID: 0096
Revises: 0095
Create Date: 2026-12-15
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0096"
down_revision: str | None = "0095"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "notifications",
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("notifications", "claimed_at")
