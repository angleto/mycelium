"""Browser Web Push subscription CRUD (channel=webpush).

The SPA subscribes the browser's PushManager with our VAPID public key and
POSTs the resulting subscription here; the reminder dispatcher reads these
rows and fans a webpush notification out to each of a user's devices.

A subscription is a destination of the person's notifications, so it is held
to the rule every destination is held to (docs/adr/0082 and 0105): it is the
person's to register and remove, it reaches nobody else, and it can name only
a push service.

- **Only the person, from the web app.** A subscription is produced by a
  browser the person is looking at. An agent credential, the CLI's token
  included, never registers one: with our public VAPID key anybody can make
  a valid subscription in a browser of their own, and registering it on the
  person's account would deliver the person's notifications to that browser,
  readable there (task fcdd05c4). The route is reserved to a person
  (``route_scopes``), and the service asks again.
- **Only the caller's own.** No argument names another person. An endpoint
  that is already another person's is refused (409), in this workspace by
  the query below and in any other by the database
  (``push_endpoint_owners``, see the model). It used to be reassigned to
  whoever registered it last.
- **Only a push service.** ``push_endpoints.endpoint_refusal``; the send
  checks it again and connects only to public addresses.
"""

from __future__ import annotations

import base64
import binascii
import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.errors import ConflictError, ForbiddenError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.membership import Role
from mycelium_core.models.push_subscription import PushEndpointOwner, PushSubscription
from mycelium_core.push_endpoints import endpoint_refusal
from mycelium_core.services import audit
from mycelium_core.services import caller as caller_svc
from mycelium_core.services.rbac import require_role

# RFC 8291: the subscription's public key is an uncompressed P-256 point, the
# auth secret 16 bytes. Anything else fails at encryption time, on every send.
_P256DH_BYTES = 65
_AUTH_BYTES = 16


def _b64url(value: str) -> bytes | None:
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError):
        return None


def _keys_valid(p256dh: str, auth: str) -> bool:
    point = _b64url(p256dh)
    secret = _b64url(auth)
    return (
        point is not None
        and len(point) == _P256DH_BYTES
        and point[0] == 0x04
        and secret is not None
        and len(secret) == _AUTH_BYTES
    )


async def _person_only(session: AsyncSession) -> None:
    if not (await caller_svc.current(session)).is_person:
        raise ForbiddenError(MessageCode.AGENT_PERSON_ONLY)


async def upsert_subscription(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    endpoint: str,
    p256dh: str,
    auth: str,
) -> PushSubscription:
    """Register one of the CALLER's devices in this workspace, or refresh its
    keys when the same device registers again."""
    await require_role(session, org_id, actor_id, Role.member)
    await _person_only(session)
    if endpoint_refusal(
        endpoint, get_settings().webpush_push_service_hosts
    ) is not None or not _keys_valid(p256dh, auth):
        raise UnprocessableError(MessageCode.NOTIFICATION_PUSH_SUBSCRIPTION_INVALID)
    row = (
        await session.execute(
            select(PushSubscription).where(
                PushSubscription.org_id == org_id,
                PushSubscription.endpoint == endpoint,
            )
        )
    ).scalar_one_or_none()
    if row is not None and row.user_id != actor_id:
        raise ConflictError(MessageCode.NOTIFICATION_PUSH_ENDPOINT_TAKEN)
    if row is None:
        try:
            async with session.begin_nested():
                await session.execute(
                    pg_insert(PushEndpointOwner)
                    .values(endpoint=endpoint, user_id=actor_id)
                    .on_conflict_do_nothing(index_elements=["endpoint"])
                )
                row = PushSubscription(
                    org_id=org_id, user_id=actor_id, endpoint=endpoint, p256dh=p256dh, auth=auth
                )
                session.add(row)
                await session.flush()
        except IntegrityError as exc:
            # The endpoint is another person's in some workspace this session
            # cannot see (the foreign key to its owner), or a concurrent
            # registration of the same endpoint here won the unique key.
            raise ConflictError(MessageCode.NOTIFICATION_PUSH_ENDPOINT_TAKEN) from exc
    else:
        row.p256dh = p256dh
        row.auth = auth
        await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="push_subscription",
        entity_id=row.id,
        action="subscribe",
        diff={},
    )
    return row


async def list_subscriptions(
    session: AsyncSession, *, org_id: uuid.UUID, user_id: uuid.UUID
) -> Sequence[PushSubscription]:
    return (
        (
            await session.execute(
                select(PushSubscription)
                .where(
                    PushSubscription.org_id == org_id,
                    PushSubscription.user_id == user_id,
                )
                .order_by(PushSubscription.created_at)
            )
        )
        .scalars()
        .all()
    )


async def delete_subscription(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    endpoint: str,
) -> bool:
    """Remove the caller's subscription for ``endpoint`` (browser unsubscribe
    or a stale row). Returns True if a row was deleted."""
    await require_role(session, org_id, actor_id, Role.member)
    await _person_only(session)
    row = (
        await session.execute(
            select(PushSubscription).where(
                PushSubscription.org_id == org_id,
                PushSubscription.user_id == actor_id,
                PushSubscription.endpoint == endpoint,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return False
    # The endpoint's owner row goes with its last subscription, in this
    # statement, by the trigger ``trg_push_subscriptions_release_owner``.
    await session.delete(row)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="push_subscription",
        entity_id=None,
        action="unsubscribe",
        diff={},
    )
    return True
