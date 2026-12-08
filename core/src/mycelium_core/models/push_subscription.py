"""Browser Web Push subscriptions (RFC 8030/8291).

One row per (user, device/browser) push endpoint. Unlike email/telegram a
user has MANY subscriptions, so the channel pref (``notification_prefs``
with ``channel='webpush'``) is just the on/off switch and the reminder
dispatcher fans out to every subscription here. A subscription is pruned
when the push service reports the endpoint gone (404/410) at send time.

An endpoint belongs to one person, in every workspace at once
(``PushEndpointOwner``). A subscription row is per workspace and under the
workspace's row-level security, so no query of one workspace can see that
another person registered the same endpoint in another: the rule is kept by
the database instead, by a foreign key from the pair (endpoint, user) to the
one owner of the endpoint (migration 0064). Within a workspace the endpoint
is unique, so one person and one row; and the application may update only a
subscription's keys, never whose it is or where it points.
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, OrgScopedMixin, TimestampMixin, UUIDPKMixin
from mycelium_core.push_endpoints import CANONICAL_ENDPOINT_CHECK


class PushEndpointOwner(Base):
    """Whose a push endpoint is, across every workspace. Not org-scoped: the
    device is the person's, not the workspace's. Row-level security shows a
    person only their own rows; the foreign key from ``push_subscriptions``
    and the primary key are checked by the database whatever a session sees,
    so a second person's subscription to the same endpoint is refused in any
    workspace."""

    __tablename__ = "push_endpoint_owners"
    __table_args__ = (
        UniqueConstraint("endpoint", "user_id", name="uq_push_endpoint_owners_endpoint_user_id"),
    )

    # The endpoint's key (``PushSubscription.endpoint_key``), not the URL sent.
    endpoint: Mapped[str] = mapped_column(String(2048), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class PushSubscription(UUIDPKMixin, OrgScopedMixin, TimestampMixin, Base):
    __tablename__ = "push_subscriptions"
    __table_args__ = (
        UniqueConstraint("org_id", "endpoint_key", name="uq_push_subscriptions_org_endpoint_key"),
        ForeignKeyConstraint(
            ["endpoint_key", "user_id"],
            ["push_endpoint_owners.endpoint", "push_endpoint_owners.user_id"],
            name="fk_push_subscriptions_endpoint_owner",
        ),
        # The key is the one spelling (push_endpoints.canonical_endpoint): the
        # owner compares strings. The URL sent is only held to https here;
        # the rest of its rules need a URL parser, and are asked on write and
        # again on send (push_endpoints.endpoint_refusal).
        CheckConstraint(CANONICAL_ENDPOINT_CHECK, name="endpoint_key_canonical"),
        CheckConstraint("endpoint ~* '^https://'", name="endpoint_https"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # The push service URL the browser handed us (RFC 8030). Long: FCM /
    # Mozilla autopush endpoints routinely exceed 512 chars.
    endpoint: Mapped[str] = mapped_column(String(2048), nullable=False)
    # Whose device it is: the endpoint in its one spelling, which the owner
    # row and the workspace's unique key compare. Never sent: a push service
    # may compare its URLs byte for byte, so the send uses ``endpoint``.
    endpoint_key: Mapped[str] = mapped_column(String(2048), nullable=False)
    # The subscription's public key (p256dh) and auth secret, base64url;
    # pywebpush encrypts the payload to these (RFC 8291).
    p256dh: Mapped[str] = mapped_column(String(256), nullable=False)
    auth: Mapped[str] = mapped_column(String(256), nullable=False)
