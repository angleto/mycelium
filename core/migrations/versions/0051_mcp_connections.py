"""Remote MCP servers a person connected Mycelium to, as an OAuth client (docs/adr/0095).

``mcp_connections``  one row per connection: the server, what discovery found
                     at its authorization server (token and revocation
                     endpoints, the resource), Mycelium's registration there,
                     and the grant. Secrets are Fernet envelopes; the nonce that
                     makes the consent callback single-use is a SHA-256.

Row-level security binds a row to its workspace AND to its owner: a connection
holds one person's authorization at a third party, so another member of the
same workspace, the workspace owner included, does not see it. FORCE, so a
SECURITY DEFINER function invoked by the app is bound too.

``mcp_connection_status`` is a native enum: pending, active, reconsent_required,
revoked.

Nothing is backfilled: no connection exists before this revision.

Revision ID: 0051
Revises: 0050
Create Date: 2026-12-04
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ENUM
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0051"
down_revision: str | None = "0050"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PRED = (
    "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"
    " AND owner_user_id = "
    "(NULLIF(current_setting('app.current_user'::text, true), ''::text))::uuid"
)

_STATUS = ENUM(
    "pending",
    "active",
    "reconsent_required",
    "revoked",
    name="mcp_connection_status",
    create_type=False,
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        "CREATE TYPE mcp_connection_status AS ENUM "
        "('pending', 'active', 'reconsent_required', 'revoked')"
    )
    url = sa.String(2048)
    op.create_table(
        "mcp_connections",
        sa.Column("id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("owner_user_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("server_url", url, nullable=False),
        sa.Column("status", _STATUS, nullable=False, server_default="pending"),
        sa.Column("resource", url, nullable=True),
        sa.Column("issuer", url, nullable=True),
        sa.Column("authorization_endpoint", url, nullable=True),
        sa.Column("token_endpoint", url, nullable=True),
        sa.Column("revocation_endpoint", url, nullable=True),
        sa.Column("scope", sa.Text(), nullable=True),
        sa.Column("redirect_uri", url, nullable=True),
        sa.Column("client_id", sa.Text(), nullable=True),
        sa.Column("token_endpoint_auth_method", sa.String(32), nullable=True),
        sa.Column("client_secret_encrypted", sa.Text(), nullable=True),
        sa.Column("client_secret_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pkce_verifier_encrypted", sa.Text(), nullable=True),
        sa.Column("state_nonce_sha256", sa.LargeBinary(), nullable=True),
        sa.Column("pending_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("access_token_encrypted", sa.Text(), nullable=True),
        sa.Column("access_token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refresh_token_encrypted", sa.Text(), nullable=True),
        sa.Column("connected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_refreshed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(64), nullable=True),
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
        sa.Column("version", sa.BigInteger(), nullable=False, server_default=sa.text("1")),
        sa.PrimaryKeyConstraint("id", name="pk_mcp_connections"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_mcp_connections_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owner_user_id"],
            ["users.id"],
            name="fk_mcp_connections_owner_user_id_users",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "length(name) >= 1 AND length(name) <= 120", name="ck_mcp_connections_name_len"
        ),
        sa.CheckConstraint(
            "server_url LIKE 'https://%'", name="ck_mcp_connections_server_url_https"
        ),
        # A revoked connection holds no credential at all.
        sa.CheckConstraint(
            "status <> 'revoked' OR (access_token_encrypted IS NULL "
            "AND refresh_token_encrypted IS NULL AND pkce_verifier_encrypted IS NULL "
            "AND client_secret_encrypted IS NULL)",
            name="ck_mcp_connections_revoked_holds_nothing",
        ),
    )
    op.create_index("ix_mcp_connections_org_id", "mcp_connections", ["org_id"])
    op.create_index(
        "ix_mcp_connections_owner_user_id", "mcp_connections", ["org_id", "owner_user_id"]
    )
    op.execute("ALTER TABLE mcp_connections ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE mcp_connections FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY p_mcp_connections ON mcp_connections USING ({_PRED}) WITH CHECK ({_PRED})"
    )
    create_owner_session_policy(op.get_bind(), "mcp_connections")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE mcp_connections TO mycelium_app")


def downgrade() -> None:
    op.drop_table("mcp_connections")
    op.execute("DROP TYPE IF EXISTS mcp_connection_status")
