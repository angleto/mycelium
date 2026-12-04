"""A remote MCP server a person connected Mycelium to (migration 0051, ADR-0095).

Mycelium is the OAuth CLIENT here: it registered itself at the server's
authorization server, the person consented there, and the row holds what is
needed to call the server on their behalf later. One row per connection, owned
by one person: row-level security shows it to its owner only, so a teammate
in the same workspace is told it does not exist.

Every secret is a Fernet envelope (``crypto.encrypt_secret``): the client
secret, if the authorization server made Mycelium a confidential client; the
access and refresh tokens; and, while consent is pending, the PKCE verifier.
The nonce that makes the callback single-use is stored as its SHA-256.
"""

from __future__ import annotations

import datetime
import enum
import uuid

from sqlalchemy import DateTime, ForeignKey, LargeBinary, String, Text
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import (
    Base,
    OrgScopedMixin,
    TimestampMixin,
    UUIDPKMixin,
    VersionMixin,
)


class McpConnectionStatus(enum.StrEnum):
    #: Registered, waiting for the person to consent at the server.
    pending = "pending"
    #: Holds tokens the server accepts.
    active = "active"
    #: The server refused the refresh token, the client secret expired, or a
    #: consent failed: only the person can fix it, by connecting again.
    reconsent_required = "reconsent_required"
    #: Disconnected by its owner. Terminal: tokens wiped.
    revoked = "revoked"


class McpConnection(UUIDPKMixin, OrgScopedMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "mcp_connections"

    owner_user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    server_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    status: Mapped[McpConnectionStatus] = mapped_column(
        SAEnum(
            McpConnectionStatus,
            name="mcp_connection_status",
            native_enum=True,
            create_type=False,
        ),
        nullable=False,
        server_default="pending",
    )
    # What discovery found, kept so a refresh or a revoke never re-discovers.
    resource: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    issuer: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    authorization_endpoint: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    token_endpoint: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    revocation_endpoint: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    scope: Mapped[str | None] = mapped_column(Text, nullable=True)
    redirect_uri: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # The registration.
    client_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_endpoint_auth_method: Mapped[str | None] = mapped_column(String(32), nullable=True)
    client_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_secret_expires_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # The pending consent.
    pkce_verifier_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    state_nonce_sha256: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    pending_expires_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # The grant.
    access_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    access_token_expires_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    refresh_token_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    connected_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_refreshed_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: A short machine-readable reason (``invalid_grant``, ``client_secret_expired``,
    #: ``exchange_failed``, ``revocation_failed``): never a remote's raw answer.
    last_error: Mapped[str | None] = mapped_column(String(64), nullable=True)
