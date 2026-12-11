"""A person's passkeys and the challenges they sign (migration 0086,
docs/adr/0112).

Global, like ``users`` and ``refresh_tokens``: a passkey is the person's,
not a workspace's, and a challenge is issued before any workspace's act
runs. No row-level policy: every read is by the person's id from their
session, or by the id of a challenge the server issued to them.
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, LargeBinary, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, TimestampMixin, UUIDPKMixin


class Passkey(UUIDPKMixin, TimestampMixin, Base):
    """One WebAuthn credential a person registered from the web app.

    ``credential_data`` is the authenticator's attested credential data as
    it sent it (AAGUID, credential id, COSE public key), parsed by the
    WebAuthn library and never by hand. ``sign_count`` is the counter of the
    last assertion accepted: an assertion whose counter does not move past it
    is refused, since only a copy of the key would sign one (an
    authenticator that keeps no counter sends 0 every time, and is accepted
    with 0)."""

    __tablename__ = "passkeys"

    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    credential_id: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, unique=True)
    credential_data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    sign_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    last_used_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class PasskeyChallenge(UUIDPKMixin, TimestampMixin, Base):
    """A challenge the server issued to a person, used once before
    ``expires_at``.

    ``purpose`` ``register``: the challenge of a new passkey's creation.
    ``confirm``: the challenge of a confirmation; what the authenticator
    signs is not ``nonce`` but a digest binding it to ``confirmation_id``,
    the person and the digest of what the page showed
    (``services.passkeys.bound``), so it is computed again when the
    assertion comes back, from what the server holds then."""

    __tablename__ = "passkey_challenges"
    __table_args__ = (
        CheckConstraint("purpose IN ('register', 'confirm')", name="purpose"),
        CheckConstraint(
            "(purpose = 'confirm') = (confirmation_id IS NOT NULL)",
            name="confirmation",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    confirmation_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    expires_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    used_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
