"""Inbound connectors: an external system pushes notes and tasks (docs/adr/0086).

``ingest_connectors``  one row per external source a person configured (a
                     Zapier zap, a script). It owns its bearer key, stored
                     only as ``keyed_secret`` digests with a grace window on
                     rotation, the kinds it may create, and the project an
                     item lands in. ``acting_user_id`` is the person the
                     connector writes as: removing them from the workspace
                     stops the connector, because every write re-checks their
                     membership. ENABLE but not FORCE row-level security, like
                     ``issuer_api_keys``: the key verifier below runs as the
                     owner and has to find a key before it knows the tenant.

``ingest_items``     one row per ``(connector, external_ref)``: the note or
                     task the reference became, the digest of the payload last
                     applied and the target version it left behind. It is the
                     idempotency claim (the unique index, taken in the
                     transaction of the write) and the upsert key at once.
                     FORCE row-level security. It stores no payload: the
                     content lives once, in the note or task.

``authenticate_ingest_connector_key(bytea)``  SECURITY DEFINER verifier:
                     current digest first, then the grace digest inside its
                     window; revocation and expiry kill both; throttled
                     last-used telemetry.

``ingest_connector`` joins the actor kinds of ``activity_log`` and
``entity_revision``.

Nothing is backfilled: no connector exists before this revision.

Revision ID: 0045
Revises: 0044
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0045"
down_revision: str | None = "0044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"

_ACTOR_KINDS_BEFORE = (
    "human_direct",
    "human_api",
    "human_telegram",
    "agent_run",
    "mcp_token",
    "system",
    "issuer_api_key",
    "payment_connector",
)
_ACTOR_KINDS_AFTER = (*_ACTOR_KINDS_BEFORE, "ingest_connector")


def _kinds_sql(kinds: Sequence[str]) -> str:
    return ", ".join(f"'{k}'" for k in kinds)


def _set_actor_kinds(kinds: Sequence[str]) -> None:
    op.execute("ALTER TABLE activity_log DROP CONSTRAINT ck_activity_log_actor_kind")
    op.execute(
        "ALTER TABLE activity_log ADD CONSTRAINT ck_activity_log_actor_kind "
        f"CHECK (actor_kind IN ({_kinds_sql(kinds)}))"
    )
    op.execute(
        "ALTER TABLE entity_revision "
        "DROP CONSTRAINT ck_entity_revision_ck_entity_revision_actor_kind"
    )
    op.execute(
        "ALTER TABLE entity_revision ADD CONSTRAINT "
        "ck_entity_revision_ck_entity_revision_actor_kind "
        f"CHECK ((actor_kind)::text IN ({_kinds_sql(kinds)}))"
    )


_AUTHENTICATE_FN = """
CREATE FUNCTION public.authenticate_ingest_connector_key(
    p_hash bytea,
    OUT out_connector_id uuid,
    OUT out_org_id uuid,
    OUT out_acting_user_id uuid,
    OUT out_matched_previous boolean,
    OUT out_last_used_at timestamp with time zone
) RETURNS SETOF record
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
    DECLARE
      v_id uuid;
      v_org uuid;
      v_user uuid;
      v_expires timestamptz;
      v_revoked timestamptz;
      v_last_used timestamptz;
      v_prev_last_used timestamptz;
      v_matched_prev boolean := false;
      v_prev_org text := current_setting('app.current_org', true);
      v_prev_user text := current_setting('app.current_user', true);
    BEGIN
      PERFORM set_config('app.current_org', '', true);
      PERFORM set_config('app.current_user', '', true);

      SELECT c.id, c.org_id, c.acting_user_id, c.expires_at, c.revoked_at, c.last_used_at
        INTO v_id, v_org, v_user, v_expires, v_revoked, v_last_used
        FROM ingest_connectors c
        WHERE c.key_hash = p_hash;

      IF v_id IS NULL THEN
        SELECT c.id, c.org_id, c.acting_user_id, c.expires_at, c.revoked_at,
               c.previous_key_last_used_at
          INTO v_id, v_org, v_user, v_expires, v_revoked, v_prev_last_used
          FROM ingest_connectors c
          WHERE c.previous_key_hash = p_hash
            AND c.previous_key_expires_at IS NOT NULL
            AND c.previous_key_expires_at > now();
        IF v_id IS NOT NULL THEN
          v_matched_prev := true;
        END IF;
      END IF;

      IF v_id IS NULL
         OR v_revoked IS NOT NULL
         OR v_expires <= now() THEN
        PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
        PERFORM set_config('app.current_user', coalesce(v_prev_user, ''), true);
        RETURN;
      END IF;

      PERFORM set_config('app.current_org', v_org::text, true);
      IF v_matched_prev THEN
        IF v_prev_last_used IS NULL OR v_prev_last_used < now() - interval '60 seconds' THEN
          UPDATE ingest_connectors SET previous_key_last_used_at = now() WHERE id = v_id;
        END IF;
      ELSE
        IF v_last_used IS NULL OR v_last_used < now() - interval '60 seconds' THEN
          UPDATE ingest_connectors SET last_used_at = now() WHERE id = v_id;
        END IF;
      END IF;
      PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
      PERFORM set_config('app.current_user', coalesce(v_prev_user, ''), true);

      out_connector_id := v_id;
      out_org_id := v_org;
      out_acting_user_id := v_user;
      out_matched_previous := v_matched_prev;
      out_last_used_at := CASE WHEN v_matched_prev THEN v_prev_last_used ELSE v_last_used END;
      RETURN NEXT;
    END
    $$;
"""

_FN_SIGNATURE = "public.authenticate_ingest_connector_key(bytea)"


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
        sa.Column("version", sa.BigInteger(), nullable=False, server_default=sa.text("1")),
    ]


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "ingest_connectors",
        sa.Column("id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("created_by", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("acting_user_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("source", sa.String(64), nullable=False),
        sa.Column(
            "accepted_kinds",
            ARRAY(sa.String(16)),
            nullable=False,
            server_default=sa.text("'{note}'::varchar[]"),
        ),
        sa.Column("default_project_tag_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("key_public_id", sa.String(24), nullable=False),
        sa.Column("key_hash", sa.LargeBinary(), nullable=False),
        sa.Column("previous_key_hash", sa.LargeBinary(), nullable=True),
        sa.Column("previous_key_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("previous_key_last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_ingest_connectors"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_ingest_connectors_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_ingest_connectors_created_by_users",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["acting_user_id"],
            ["users.id"],
            name="fk_ingest_connectors_acting_user_id_users",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["default_project_tag_id"],
            ["tags.id"],
            name="fk_ingest_connectors_default_project_tag_id_tags",
            ondelete="SET NULL",
        ),
        sa.UniqueConstraint("key_hash", name="uq_ingest_connectors_key_hash"),
        sa.UniqueConstraint("key_public_id", name="uq_ingest_connectors_key_public_id"),
        sa.CheckConstraint(
            "length(name) >= 1 AND length(name) <= 120", name="ck_ingest_connectors_name_len"
        ),
        sa.CheckConstraint(
            "length(source) >= 1 AND length(source) <= 64", name="ck_ingest_connectors_source_len"
        ),
        sa.CheckConstraint(
            "cardinality(accepted_kinds) >= 1 "
            "AND accepted_kinds <@ ARRAY['note', 'task']::varchar[]",
            name="ck_ingest_connectors_accepted_kinds",
        ),
    )
    op.create_index(
        "uq_ingest_connectors_previous_key_hash",
        "ingest_connectors",
        ["previous_key_hash"],
        unique=True,
        postgresql_where=sa.text("previous_key_hash IS NOT NULL"),
    )
    op.create_index("ix_ingest_connectors_org_id", "ingest_connectors", ["org_id"])
    # ENABLE without FORCE: see the module docstring.
    op.execute("ALTER TABLE ingest_connectors ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY p_ingest_connectors ON ingest_connectors USING ({_ORG_PRED}) "
        f"WITH CHECK ({_ORG_PRED})"
    )
    create_owner_session_policy(op.get_bind(), "ingest_connectors")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE ingest_connectors TO mycelium_app")

    op.create_table(
        "ingest_items",
        sa.Column("id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("connector_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("external_ref", sa.String(255), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("note_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("task_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("payload_sha256", sa.LargeBinary(), nullable=False),
        sa.Column("target_version", sa.BigInteger(), nullable=True),
        sa.Column("last_outcome", sa.String(24), nullable=False),
        sa.Column("response_snapshot", JSONB(), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_ingest_items"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name="fk_ingest_items_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["connector_id"],
            ["ingest_connectors.id"],
            name="fk_ingest_items_connector_id_ingest_connectors",
            ondelete="CASCADE",
        ),
        # SET NULL, not CASCADE: a person erasing the note must not erase the
        # record that the reference was already delivered, or the next
        # re-delivery would bring the erased content back.
        sa.ForeignKeyConstraint(
            ["note_id"], ["notes.id"], name="fk_ingest_items_note_id_notes", ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["task_id"], ["tasks.id"], name="fk_ingest_items_task_id_tasks", ondelete="SET NULL"
        ),
        sa.CheckConstraint("kind IN ('note', 'task')", name="ck_ingest_items_kind"),
        sa.CheckConstraint(
            "(kind = 'note' AND task_id IS NULL) OR (kind = 'task' AND note_id IS NULL)",
            name="ck_ingest_items_target_matches_kind",
        ),
        sa.CheckConstraint(
            "last_outcome IN ('created', 'updated', 'unchanged', 'kept_local_edits', "
            "'target_deleted')",
            name="ck_ingest_items_last_outcome",
        ),
        sa.CheckConstraint("length(external_ref) >= 1", name="ck_ingest_items_external_ref_len"),
    )
    op.create_index(
        "uq_ingest_items_connector_ref",
        "ingest_items",
        ["connector_id", "external_ref"],
        unique=True,
    )
    op.create_index("ix_ingest_items_org_id", "ingest_items", ["org_id"])
    op.execute("ALTER TABLE ingest_items ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE ingest_items FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY p_ingest_items ON ingest_items USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})"
    )
    create_owner_session_policy(op.get_bind(), "ingest_items")
    op.execute("GRANT SELECT, INSERT, UPDATE ON TABLE ingest_items TO mycelium_app")

    op.execute(_AUTHENTICATE_FN)
    op.execute(f"REVOKE ALL ON FUNCTION {_FN_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_FN_SIGNATURE} TO mycelium_app")

    _set_actor_kinds(_ACTOR_KINDS_AFTER)


def downgrade() -> None:
    # Audit history is not deleted to make a downgrade fit: once a connector
    # has written, narrowing the actor kinds fails on the CHECK, which is the
    # honest outcome. Before any connector wrote, it succeeds.
    _set_actor_kinds(_ACTOR_KINDS_BEFORE)
    op.execute(f"DROP FUNCTION IF EXISTS {_FN_SIGNATURE}")
    op.drop_table("ingest_items")
    op.drop_table("ingest_connectors")
