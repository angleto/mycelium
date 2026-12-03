"""Signed webhooks for workspace events, beside the invoice ones (docs/adr/0089).

``webhook_endpoints`` gains a ``scope``: ``invoices`` (bound to an issuer
profile, as since ADR-0047) or ``workspace`` (no issuer profile; it receives
task and note events, optionally only for some projects). A CHECK ties the
scope to the presence of ``issuer_profile_id``.

The destination URL can carry a secret (an IFTTT Maker URL ends with the
account's key), so it is no longer stored in clear: ``url_ciphertext`` holds
it as a Fernet envelope, like the signing secret, ``url_sha256`` serves the
no-duplicate index and ``url_hint`` (scheme and host) is what the app shows.
A migration cannot encrypt, because the key belongs to the application, not
to the database: this revision fills ``url_sha256`` and ``url_hint`` for the
existing rows and leaves their ``url`` in place; the worker seals each one
(writes the ciphertext and clears ``url``) on its first sweep. A later
revision drops ``url`` once no row carries it.

``webhook_deliveries`` gains ``entity`` / ``entity_id`` for the object a
workspace event is about; ``issuer_profile_id`` becomes nullable, with a
CHECK that only an invoice delivery may lack an entity and only a workspace
one may lack an issuer.

Revision ID: 0047
Revises: 0046
Create Date: 2026-12-03
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from urllib.parse import urlsplit

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision: str = "0047"
down_revision: str | None = "0046"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NIL = "'00000000-0000-0000-0000-000000000000'::uuid"


def _hint(url: str) -> str:
    # Mirrors services.webhooks.url_hint; duplicated on purpose, because a
    # migration must not change meaning when the service later does.
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.hostname or ''}/…"[:300]


def upgrade() -> None:
    op.add_column(
        "webhook_endpoints",
        sa.Column("scope", sa.String(16), nullable=False, server_default=sa.text("'invoices'")),
    )
    op.add_column(
        "webhook_endpoints",
        sa.Column(
            "project_tag_ids",
            ARRAY(PG_UUID(as_uuid=True)),
            nullable=False,
            server_default=sa.text("'{}'::uuid[]"),
        ),
    )
    op.add_column("webhook_endpoints", sa.Column("url_ciphertext", sa.Text(), nullable=True))
    op.add_column("webhook_endpoints", sa.Column("url_sha256", sa.String(64), nullable=True))
    op.add_column("webhook_endpoints", sa.Column("url_hint", sa.String(300), nullable=True))
    op.alter_column("webhook_endpoints", "issuer_profile_id", nullable=True)
    op.alter_column("webhook_endpoints", "url", nullable=True)

    # The migrate session is the owner's, which ``owner_session_all`` lets see
    # every workspace's rows.
    conn = op.get_bind()
    for ep_id, url in conn.execute(sa.text("SELECT id, url FROM webhook_endpoints")).fetchall():
        conn.execute(
            sa.text("UPDATE webhook_endpoints SET url_sha256 = :h, url_hint = :t WHERE id = :i"),
            {"h": hashlib.sha256(url.encode()).hexdigest(), "t": _hint(url), "i": ep_id},
        )

    op.alter_column("webhook_endpoints", "url_sha256", nullable=False)
    op.alter_column("webhook_endpoints", "url_hint", nullable=False)
    op.create_check_constraint(
        "ck_webhook_endpoints_scope",
        "webhook_endpoints",
        "(scope = 'invoices' AND issuer_profile_id IS NOT NULL) "
        "OR (scope = 'workspace' AND issuer_profile_id IS NULL)",
    )
    op.create_check_constraint(
        "ck_webhook_endpoints_url_stored",
        "webhook_endpoints",
        "url IS NOT NULL OR url_ciphertext IS NOT NULL",
    )
    op.drop_index("uq_webhook_endpoints_active_url", table_name="webhook_endpoints")
    op.execute(
        "CREATE UNIQUE INDEX uq_webhook_endpoints_active_url ON webhook_endpoints "
        f"(org_id, scope, COALESCE(issuer_profile_id, {_NIL}), url_sha256) "
        "WHERE revoked_at IS NULL"
    )

    op.add_column("webhook_deliveries", sa.Column("entity", sa.String(32), nullable=True))
    op.add_column(
        "webhook_deliveries", sa.Column("entity_id", PG_UUID(as_uuid=True), nullable=True)
    )
    op.alter_column("webhook_deliveries", "issuer_profile_id", nullable=True)
    op.create_check_constraint(
        "ck_webhook_deliveries_subject",
        "webhook_deliveries",
        "issuer_profile_id IS NOT NULL OR (entity IS NOT NULL AND entity_id IS NOT NULL)",
    )
    op.create_index(
        "ix_webhook_deliveries_entity",
        "webhook_deliveries",
        ["entity", "entity_id"],
        postgresql_where=sa.text("entity IS NOT NULL"),
    )


def downgrade() -> None:
    # A workspace endpoint has no issuer profile and cannot exist below this
    # revision, and a sealed URL cannot be decrypted here. Both are refused
    # rather than dropped: the operator decides (revoke and purge them in the
    # app, or let the worker's absence keep them unsealed) before stepping down.
    op.drop_index("ix_webhook_deliveries_entity", table_name="webhook_deliveries")
    op.drop_constraint("ck_webhook_deliveries_subject", "webhook_deliveries", type_="check")
    op.alter_column("webhook_deliveries", "issuer_profile_id", nullable=False)
    op.drop_column("webhook_deliveries", "entity_id")
    op.drop_column("webhook_deliveries", "entity")

    op.drop_index("uq_webhook_endpoints_active_url", table_name="webhook_endpoints")
    op.drop_constraint("ck_webhook_endpoints_url_stored", "webhook_endpoints", type_="check")
    op.drop_constraint("ck_webhook_endpoints_scope", "webhook_endpoints", type_="check")
    op.alter_column("webhook_endpoints", "url", nullable=False)
    op.alter_column("webhook_endpoints", "issuer_profile_id", nullable=False)
    op.create_index(
        "uq_webhook_endpoints_active_url",
        "webhook_endpoints",
        ["issuer_profile_id", "url"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.drop_column("webhook_endpoints", "url_hint")
    op.drop_column("webhook_endpoints", "url_sha256")
    op.drop_column("webhook_endpoints", "url_ciphertext")
    op.drop_column("webhook_endpoints", "project_tag_ids")
    op.drop_column("webhook_endpoints", "scope")
