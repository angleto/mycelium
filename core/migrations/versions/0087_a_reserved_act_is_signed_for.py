"""A person's reserved act runs only once their passkey signed for it
(docs/adr/0112, task 6568cd4d).

``step_ups``  one row per reserved act a person's session asked for without
              a passkey's signature: the act as the server received it
              (method, path, the headers that decide where and with what
              authority it runs, the body), the digest of all of it, a
              nonce, and when the person approved it and when the act that
              matched it ran. The page that asks the person to approve
              shows the act from this row, and the signature covers the
              digest of what the page shows, so what is approved is what
              runs.

Global and without row-level security, like ``passkey_challenges``: a step
up is the person's, asked before any workspace's act runs, and every read is
by the person's id from their session. A new table: no existing row is read
or rewritten.

Revision ID: 0087
Revises: 0086
Create Date: 2026-12-12
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision: str = "0087"
down_revision: str | None = "0086"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "step_ups",
        sa.Column("id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("nonce", sa.LargeBinary(), nullable=False),
        sa.Column("act_digest", sa.LargeBinary(), nullable=False),
        sa.Column("method", sa.String(8), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("route", sa.Text(), nullable=False),
        sa.Column("workspace_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("authority", sa.Text(), nullable=False),
        sa.Column("content_type", sa.Text(), nullable=False),
        sa.Column("body", sa.LargeBinary(), nullable=True),
        sa.Column("body_size", sa.Integer(), nullable=False),
        sa.Column("body_sha256", sa.LargeBinary(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_step_ups"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_step_ups_user_id_users", ondelete="CASCADE"
        ),
        # An act runs after its approval, never before; the naming
        # convention prefixes these names.
        sa.CheckConstraint(
            "used_at IS NULL OR approved_at IS NOT NULL", name="used_after_approved"
        ),
        sa.CheckConstraint("octet_length(act_digest) = 32", name="digest"),
    )
    op.create_index("ix_step_ups_user_id", "step_ups", ["user_id"])
    op.create_index("ix_step_ups_expires_at", "step_ups", ["expires_at"])
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.step_ups TO mycelium_app")


def downgrade() -> None:
    op.execute("REVOKE ALL ON TABLE public.step_ups FROM mycelium_app")
    op.drop_index("ix_step_ups_expires_at", table_name="step_ups")
    op.drop_index("ix_step_ups_user_id", table_name="step_ups")
    op.drop_table("step_ups")
