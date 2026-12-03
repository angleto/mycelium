"""Who wrote a time entry, when it was not the person (docs/adr/0089).

``time_entries.entered_by_kind``  the credential kind of the model that wrote
                     the entry (``mcp_token``, ``human_telegram``, ...); NULL
                     when the person wrote it, which is every row before this
                     revision: until now only a person could add an entry.
``time_entries.entered_by``  the assistant's identity when the credential is
                     bound to one; NULL otherwise. ``ON DELETE SET NULL``:
                     deleting an assistant never deletes billed time, and the
                     kind still says a model wrote it.

Revision ID: 0046
Revises: 0045
Create Date: 2026-12-03
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision: str = "0046"
down_revision: str | None = "0045"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("time_entries", sa.Column("entered_by_kind", sa.String(40), nullable=True))
    op.add_column(
        "time_entries",
        sa.Column(
            "entered_by",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("identities.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("time_entries", "entered_by")
    op.drop_column("time_entries", "entered_by_kind")
