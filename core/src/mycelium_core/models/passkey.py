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

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
)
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


class StepUp(UUIDPKMixin, TimestampMixin, Base):
    """A reserved act a person's session asked for, held until the person's
    passkey signs for it (migration 0087, ``services.step_up``).

    The act is kept as the server received it: ``method``, ``path`` with its
    query, ``route`` (the route's name, what the approval page calls it),
    ``workspace_id`` and ``authority`` (the request headers that decide
    where and as what it runs), ``content_type``, and the body measured
    (``body_size``, ``body_sha256``). ``body`` is not the body received: it
    is what the approval page shows, the whole body with its credentials
    taken out (``step_up.rendered``), and it is cleared when the act is
    spent. ``act_digest`` is the digest of all of it, and what
    the passkey signs is that digest bound to ``nonce``, the row and the
    person. ``approved_at`` is set by the signature, ``used_at`` by the one
    request that matched the digest and ran."""

    __tablename__ = "step_ups"
    __table_args__ = (
        CheckConstraint("used_at IS NULL OR approved_at IS NOT NULL", name="used_after_approved"),
        CheckConstraint("octet_length(act_digest) = 32", name="digest"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    nonce: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    act_digest: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    method: Mapped[str] = mapped_column(String(8), nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    route: Mapped[str] = mapped_column(Text, nullable=False)
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    authority: Mapped[str] = mapped_column(Text, nullable=False)
    content_type: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    body_size: Mapped[int] = mapped_column(Integer, nullable=False)
    body_sha256: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    expires_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    approved_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    used_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
