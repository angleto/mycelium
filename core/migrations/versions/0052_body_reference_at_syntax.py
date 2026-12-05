"""The written reference ``@<id>`` in the body-reference projection (docs/adr/0096).

``body_reference.syntax`` admits ``at``, the form a person and an agent write
from now on: ``@7d101690``, or typed, ``@task:7d101690``. A typed token keeps
its kind (``task:`` and a full UUID is 41 characters), so ``token`` widens
from 36 to 48.

Nothing is backfilled: no body holds an ``@`` followed by an entity code
before this revision (counted on production, 2026-12-05). The projection
picks the new syntax up as bodies are written, and the migration of the old
syntaxes (task 17013870) rewrites them.

Revision ID: 0052
Revises: 0051
Create Date: 2026-12-05
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0052"
down_revision: str | None = "0051"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("ck_body_reference_syntax", "body_reference", type_="check")
    op.create_check_constraint(
        "ck_body_reference_syntax",
        "body_reference",
        "syntax IN ('at', 'mention', 'chip', 'bare')",
    )
    op.alter_column(
        "body_reference",
        "token",
        existing_type=sa.String(36),
        type_=sa.String(48),
        existing_nullable=False,
    )


def downgrade() -> None:
    # An ``at`` row has no meaning under the old rule, and a 48-character
    # token does not fit the old column: both go before the narrowing.
    op.execute("DELETE FROM body_reference WHERE syntax = 'at'")
    op.alter_column(
        "body_reference",
        "token",
        existing_type=sa.String(48),
        type_=sa.String(36),
        existing_nullable=False,
    )
    op.drop_constraint("ck_body_reference_syntax", "body_reference", type_="check")
    op.create_check_constraint(
        "ck_body_reference_syntax",
        "body_reference",
        "syntax IN ('mention', 'chip', 'bare')",
    )
