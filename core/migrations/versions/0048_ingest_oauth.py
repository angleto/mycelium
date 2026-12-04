"""An inbound connector is reachable over OAuth (docs/adr/0091).

``oauth_clients``          gains a secret: a hand-registered client may be
                           CONFIDENTIAL (``mycelium_cc_`` ids), proving itself
                           at /token with ``client_secret_basic`` or
                           ``client_secret_post``. Only the ``keyed_secret``
                           digest is stored, and only on ``manual`` rows: a
                           dynamic registration is unauthenticated input and
                           never holds a secret.
``oauth_authorization_requests``  gains ``purpose`` (``assistant``, the only
                           thing a consent produced before, or ``ingest``) and
                           the connector a person chose on the consent page.
``ingest_oauth_grants``    one row per approved consent for a connector: which
                           client holds it, where its codes went, who approved
                           it and when, when it was last used, when revoked.
                           Workspace RLS, ENABLE without FORCE like
                           ``ingest_connectors``: the verifiers below run as
                           the owner and must find a token before they know
                           the tenant.
``ingest_oauth_tokens``    the digests of the access and refresh tokens a
                           grant issued. A refresh token is single use;
                           ``used_at`` is what tells a replay from a first
                           use. Same RLS as the grants.
``authenticate_ingest_oauth_access(bytea)``  SECURITY DEFINER verifier of an
                           access token: live token, live grant, live
                           connector; throttled last-used telemetry on the
                           grant.
``find_ingest_oauth_refresh(bytea)``  SECURITY DEFINER lookup of a refresh
                           token and the state the refresh decision needs. It
                           changes nothing: the decision and its writes run in
                           the tenant session the caller opens with what this
                           returns.

Nothing is backfilled: no grant exists before this revision, and every
existing authorization request was for an assistant.

Revision ID: 0048
Revises: 0047
Create Date: 2026-12-04
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0048"
down_revision: str | None = "0047"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"

_ACCESS_FN = """
CREATE FUNCTION public.authenticate_ingest_oauth_access(
    p_hash bytea,
    OUT out_connector_id uuid,
    OUT out_org_id uuid,
    OUT out_acting_user_id uuid,
    OUT out_grant_id uuid
) RETURNS SETOF record
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
    DECLARE
      v_grant uuid;
      v_org uuid;
      v_connector uuid;
      v_user uuid;
      v_last_used timestamptz;
      v_prev_org text := current_setting('app.current_org', true);
      v_prev_user text := current_setting('app.current_user', true);
    BEGIN
      PERFORM set_config('app.current_org', '', true);
      PERFORM set_config('app.current_user', '', true);
      SELECT g.id, g.org_id, g.connector_id, c.acting_user_id, g.last_used_at
        INTO v_grant, v_org, v_connector, v_user, v_last_used
        FROM ingest_oauth_tokens t
        JOIN ingest_oauth_grants g ON g.id = t.grant_id
        JOIN ingest_connectors c ON c.id = g.connector_id
        WHERE t.token_hash = p_hash
          AND t.kind = 'access'
          AND t.expires_at > now()
          AND g.revoked_at IS NULL
          AND c.revoked_at IS NULL;
      IF v_grant IS NULL THEN
        PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
        PERFORM set_config('app.current_user', coalesce(v_prev_user, ''), true);
        RETURN;
      END IF;
      PERFORM set_config('app.current_org', v_org::text, true);
      IF v_last_used IS NULL OR v_last_used < now() - interval '60 seconds' THEN
        UPDATE ingest_oauth_grants SET last_used_at = now() WHERE id = v_grant;
      END IF;
      PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
      PERFORM set_config('app.current_user', coalesce(v_prev_user, ''), true);
      out_connector_id := v_connector;
      out_org_id := v_org;
      out_acting_user_id := v_user;
      out_grant_id := v_grant;
      RETURN NEXT;
    END
    $$;
"""

_REFRESH_FN = """
CREATE FUNCTION public.find_ingest_oauth_refresh(
    p_hash bytea,
    OUT out_token_id uuid,
    OUT out_grant_id uuid,
    OUT out_org_id uuid,
    OUT out_connector_id uuid,
    OUT out_acting_user_id uuid,
    OUT out_client_id text,
    OUT out_used_at timestamp with time zone,
    OUT out_expires_at timestamp with time zone,
    OUT out_grant_revoked_at timestamp with time zone,
    OUT out_connector_revoked_at timestamp with time zone
) RETURNS SETOF record
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
    DECLARE
      v_prev_org text := current_setting('app.current_org', true);
      v_prev_user text := current_setting('app.current_user', true);
    BEGIN
      PERFORM set_config('app.current_org', '', true);
      PERFORM set_config('app.current_user', '', true);
      RETURN QUERY
        SELECT t.id, g.id, g.org_id, g.connector_id, c.acting_user_id, g.client_id,
               t.used_at, t.expires_at, g.revoked_at, c.revoked_at
          FROM ingest_oauth_tokens t
          JOIN ingest_oauth_grants g ON g.id = t.grant_id
          JOIN ingest_connectors c ON c.id = g.connector_id
          WHERE t.token_hash = p_hash
            AND t.kind = 'refresh'
            AND t.expires_at > now();
      PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
      PERFORM set_config('app.current_user', coalesce(v_prev_user, ''), true);
    END
    $$;
"""

_ACCESS_SIG = "public.authenticate_ingest_oauth_access(bytea)"
_REFRESH_SIG = "public.find_ingest_oauth_refresh(bytea)"


def _timestamps() -> list[sa.Column[Any]]:
    return [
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
    ]


def _rls(table: str) -> None:
    op.create_index(f"ix_{table}_org_id", table, ["org_id"])
    # ENABLE without FORCE: see the module docstring.
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{table} ON {table} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), table)
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO mycelium_app")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")

    op.add_column("oauth_clients", sa.Column("client_secret_hash", sa.LargeBinary(), nullable=True))
    op.add_column(
        "oauth_clients",
        sa.Column("client_secret_rotated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "ck_oauth_clients_secret_only_manual",
        "oauth_clients",
        "client_secret_hash IS NULL OR registration = 'manual'",
    )
    op.create_index(
        "uq_oauth_clients_client_secret_hash",
        "oauth_clients",
        ["client_secret_hash"],
        unique=True,
        postgresql_where=sa.text("client_secret_hash IS NOT NULL"),
    )

    op.add_column(
        "oauth_authorization_requests",
        sa.Column("purpose", sa.String(16), nullable=False, server_default=sa.text("'assistant'")),
    )
    op.create_check_constraint(
        "ck_oauth_authorization_requests_purpose",
        "oauth_authorization_requests",
        "purpose IN ('assistant', 'ingest')",
    )
    # No foreign key: the request table is pre-tenant and its rows are swept
    # on their own schedule; the exchange re-reads the connector in the
    # approver's tenant session and refuses one that is gone or revoked.
    op.add_column(
        "oauth_authorization_requests",
        sa.Column("ingest_connector_id", PG_UUID(as_uuid=True), nullable=True),
    )

    op.create_table(
        "ingest_oauth_grants",
        sa.Column("id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("connector_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("client_id", sa.Text(), nullable=False),
        sa.Column("client_name", sa.String(100), nullable=False),
        sa.Column("client_registration", sa.String(32), nullable=False),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column("approved_by_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_reason", sa.String(32), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_ingest_oauth_grants"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_ingest_oauth_grants_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["connector_id"],
            ["ingest_connectors.id"],
            name="fk_ingest_oauth_grants_connector_id_ingest_connectors",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["approved_by_id"],
            ["users.id"],
            name="fk_ingest_oauth_grants_approved_by_id_users",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "revoked_reason IS NULL OR revoked_reason IN "
            "('person', 'refresh_reuse', 'client_removed')",
            name="ck_ingest_oauth_grants_revoked_reason",
        ),
        sa.CheckConstraint(
            "(revoked_at IS NULL) = (revoked_reason IS NULL)",
            name="ck_ingest_oauth_grants_revoked_pair",
        ),
    )
    op.create_index("ix_ingest_oauth_grants_connector_id", "ingest_oauth_grants", ["connector_id"])
    op.create_index("ix_ingest_oauth_grants_client_id", "ingest_oauth_grants", ["client_id"])
    _rls("ingest_oauth_grants")

    op.create_table(
        "ingest_oauth_tokens",
        sa.Column("id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("grant_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("token_hash", sa.LargeBinary(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_ingest_oauth_tokens"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_ingest_oauth_tokens_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["grant_id"],
            ["ingest_oauth_grants.id"],
            name="fk_ingest_oauth_tokens_grant_id_ingest_oauth_grants",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("token_hash", name="uq_ingest_oauth_tokens_token_hash"),
        sa.CheckConstraint("kind IN ('access', 'refresh')", name="ck_ingest_oauth_tokens_kind"),
        sa.CheckConstraint(
            "used_at IS NULL OR kind = 'refresh'", name="ck_ingest_oauth_tokens_used_only_refresh"
        ),
    )
    op.create_index("ix_ingest_oauth_tokens_grant_id", "ingest_oauth_tokens", ["grant_id"])
    _rls("ingest_oauth_tokens")

    op.execute(_ACCESS_FN)
    op.execute(_REFRESH_FN)
    for sig in (_ACCESS_SIG, _REFRESH_SIG):
        op.execute(f"REVOKE ALL ON FUNCTION {sig} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {sig} TO mycelium_app")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION IF EXISTS {_REFRESH_SIG}")
    op.execute(f"DROP FUNCTION IF EXISTS {_ACCESS_SIG}")
    op.drop_table("ingest_oauth_tokens")
    op.drop_table("ingest_oauth_grants")
    op.drop_column("oauth_authorization_requests", "ingest_connector_id")
    op.drop_constraint(
        "ck_oauth_authorization_requests_purpose", "oauth_authorization_requests", type_="check"
    )
    op.drop_column("oauth_authorization_requests", "purpose")
    op.drop_index("uq_oauth_clients_client_secret_hash", table_name="oauth_clients")
    op.drop_constraint("ck_oauth_clients_secret_only_manual", "oauth_clients", type_="check")
    op.drop_column("oauth_clients", "client_secret_rotated_at")
    op.drop_column("oauth_clients", "client_secret_hash")
