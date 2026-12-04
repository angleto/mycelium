"""An inbound connector reached over OAuth (migration 0048, docs/adr/0091).

An ``IngestOAuthGrant`` is one approved consent for one connector: a person
chose the connector on the consent page, and the client that asked (a Zapier
app, an n8n credential) now holds tokens that deliver through it. The grant is
what a person sees and revokes in the settings; the tokens are its issuance.

An ``IngestOAuthToken`` is one digest: an access token (one hour) or a refresh
token (single use, rotated at every refresh). A refresh token presented a
second time, outside a short window for a client that retried, revokes the
whole grant: two parties holding the same refresh token is the signature of a
stolen one (RFC 9700 §4.14.2).
"""

from __future__ import annotations

import datetime
import enum
import uuid

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, LargeBinary, String, Text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, OrgScopedMixin, TimestampMixin, UUIDPKMixin


class IngestTokenKind(enum.StrEnum):
    access = "access"
    refresh = "refresh"


class GrantRevokedReason(enum.StrEnum):
    #: A person revoked it in the settings.
    person = "person"
    #: A refresh token was presented again after it had been used.
    refresh_reuse = "refresh_reuse"
    #: The client it was issued to was removed.
    client_removed = "client_removed"


class IngestOAuthGrant(UUIDPKMixin, OrgScopedMixin, TimestampMixin, Base):
    __tablename__ = "ingest_oauth_grants"
    __table_args__ = (
        Index("ix_ingest_oauth_grants_connector_id", "connector_id"),
        Index("ix_ingest_oauth_grants_client_id", "client_id"),
        CheckConstraint(
            "revoked_reason IS NULL OR revoked_reason IN "
            "('person', 'refresh_reuse', 'client_removed')",
            name="ck_ingest_oauth_grants_revoked_reason",
        ),
        CheckConstraint(
            "(revoked_at IS NULL) = (revoked_reason IS NULL)",
            name="ck_ingest_oauth_grants_revoked_pair",
        ),
    )

    connector_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingest_connectors.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Provenance, as resolved at /authorize: what the consent page showed.
    client_id: Mapped[str] = mapped_column(Text, nullable=False)
    client_name: Mapped[str] = mapped_column(String(100), nullable=False)
    client_registration: Mapped[str] = mapped_column(String(32), nullable=False)
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    approved_by_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approved_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_used_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoked_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)


class IngestOAuthToken(UUIDPKMixin, OrgScopedMixin, TimestampMixin, Base):
    __tablename__ = "ingest_oauth_tokens"
    __table_args__ = (
        Index("ix_ingest_oauth_tokens_grant_id", "grant_id"),
        CheckConstraint("kind IN ('access', 'refresh')", name="ck_ingest_oauth_tokens_kind"),
        CheckConstraint(
            "used_at IS NULL OR kind = 'refresh'", name="ck_ingest_oauth_tokens_used_only_refresh"
        ),
    )

    grant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("ingest_oauth_grants.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, unique=True)
    expires_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


__all__ = ["GrantRevokedReason", "IngestOAuthGrant", "IngestOAuthToken", "IngestTokenKind"]
