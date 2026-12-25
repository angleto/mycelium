"""An email account carries its server's certificate (task 54e9805d).

``email_accounts.server_certificate`` holds the PEM certificate a person
supplies for a mail server no public authority vouches for: a bridge on their
own machine, a server they run. When set it is the only one trusted for that
account; when null the system's authorities are.

Upgrade writes no row: every account that exists is verified against the
system's authorities, which nothing did before this release. Downgrade drops
the certificates supplied.

Revision ID: 0136
Revises: 0135
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0136"
down_revision: str | None = "0135"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("email_accounts", sa.Column("server_certificate", sa.Text(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("email_accounts", "server_certificate")
