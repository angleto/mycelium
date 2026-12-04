"""An inbound connector reached over OAuth: grants and their tokens (docs/adr/0091).

A person approves a consent request that asked for ``ingest:deliver`` and
chooses, on the consent page, which of their connectors the client will
deliver through. The exchange then creates a GRANT on that connector and
issues two tokens:

``mycelium_cat_``  an access token, one hour. It authenticates
                   ``POST /api/v1/ingest`` exactly as the connector's own
                   ``mycelium_ck_`` key does: same connector, same acting
                   person, same ``ingest_connector`` actor.
``mycelium_crt_``  a refresh token, single use. Each refresh returns a new
                   pair and consumes the token presented.

**Rotation and reuse.** A refresh token presented again after it was used
means two parties hold it, and one of them is not the client: the grant is
revoked whole, both tokens of every generation (RFC 9700 §4.14.2). One
exception: within ``REFRESH_REUSE_GRACE`` of the first use, a second
presentation is taken for the client retrying a refresh whose answer it lost
(or two of its workers refreshing at once) and gets a fresh pair. That window
is what the detection does not cover: a thief who replays within it is not
caught, and the grant then has two live branches until one is revoked.

**What stops a grant.** A person revoking it; revoking the connector (the
access verifier checks the connector, so every grant on it stops at once);
removing the person the connector writes as (their membership is re-checked by
every write, as for the key); removing the client it was issued to (its grants
in that workspace are revoked, and the client can no longer authenticate a
refresh anywhere, so a grant in another workspace lapses within the hour its
last access token has left).

The connector's key expiry does not apply to its grants: it is the expiry of
the key, not of the connector.
"""

from __future__ import annotations

import datetime
import secrets
import uuid
from dataclasses import dataclass

from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core import keyed_secret, security_events
from mycelium_core.db import admin_session, as_tenant, deadline
from mycelium_core.errors import ConflictError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.ingest_connector import IngestConnector
from mycelium_core.models.ingest_oauth import (
    GrantRevokedReason,
    IngestOAuthGrant,
    IngestOAuthToken,
    IngestTokenKind,
)
from mycelium_core.oauth.grants import INGEST_SCOPE, ApprovedConsent, GrantRefusal, TokenResponse
from mycelium_core.services import audit, ingest_connectors

ACCESS_PREFIX = "mycelium_cat_"
REFRESH_PREFIX = "mycelium_crt_"
_ENTROPY_BYTES = 32
_ACCESS_DOMAIN = b"ingest_oauth.access.v1:"
_REFRESH_DOMAIN = b"ingest_oauth.refresh.v1:"

#: An access token's life. Short because it is a bearer a sender holds in
#: memory and logs can catch; a client refreshes it for nothing. One hour is
#: what Zapier and n8n expect and refresh ahead of.
ACCESS_TTL = datetime.timedelta(hours=1)
#: A refresh token unused this long dies, and the client has to go through
#: the consent again. Rotation renews it at every use, so a connection that
#: delivers at least once a quarter never sees it.
REFRESH_TTL = datetime.timedelta(days=90)
#: See the module docstring, "Rotation and reuse".
REFRESH_REUSE_GRACE = datetime.timedelta(seconds=30)


def is_access_token(raw: str) -> bool:
    return raw.startswith(ACCESS_PREFIX)


def is_refresh_token(raw: str) -> bool:
    return raw.startswith(REFRESH_PREFIX)


async def _mint_pair(
    session: AsyncSession, *, org_id: uuid.UUID, grant_id: uuid.UUID
) -> tuple[str, str]:
    access = ACCESS_PREFIX + secrets.token_urlsafe(_ENTROPY_BYTES)
    refresh = REFRESH_PREFIX + secrets.token_urlsafe(_ENTROPY_BYTES)
    session.add_all(
        [
            IngestOAuthToken(
                org_id=org_id,
                grant_id=grant_id,
                kind=IngestTokenKind.access.value,
                token_hash=keyed_secret.digest(access, domain=_ACCESS_DOMAIN),
                expires_at=await deadline(session, ACCESS_TTL),
            ),
            IngestOAuthToken(
                org_id=org_id,
                grant_id=grant_id,
                kind=IngestTokenKind.refresh.value,
                token_hash=keyed_secret.digest(refresh, domain=_REFRESH_DOMAIN),
                expires_at=await deadline(session, REFRESH_TTL),
            ),
        ]
    )
    await session.flush()
    return access, refresh


def _response(access: str, refresh: str) -> TokenResponse:
    return TokenResponse(
        access_token=access,
        expires_in=int(ACCESS_TTL.total_seconds()),
        scope=(INGEST_SCOPE,),
        refresh_token=refresh,
    )


# --- issuance -------------------------------------------------------------------


class IngestGrantIssuer:
    """The credential issuer for consents whose purpose is ``ingest``
    (``oauth.issuance``). Holds no state."""

    def claims_refresh(self, raw: str) -> bool:
        return is_refresh_token(raw)

    async def issue(self, session: AsyncSession, grant: ApprovedConsent) -> TokenResponse:
        if grant.ingest_connector_id is None:
            # The dispatcher routes only ingest approvals here; anything else
            # is a wiring defect, not a client error.
            raise TypeError("IngestGrantIssuer issues for an approved ingest consent only")
        # The caller holds a code and nothing else, so the session carries no
        # tenant. The window is opened as the approver, read from the stored
        # request, never from the call.
        async with as_tenant(session, org_id=grant.org_id, user_id=grant.approver_id):
            connector = (
                await session.execute(
                    select(IngestConnector).where(
                        IngestConnector.id == grant.ingest_connector_id,
                        IngestConnector.org_id == grant.org_id,
                    )
                )
            ).scalar_one_or_none()
            # Checked again now, not only at approval: the connector may have
            # been revoked, or handed to another person, while the code waited.
            if (
                connector is None
                or connector.revoked_at is not None
                or connector.acting_user_id != grant.approver_id
            ):
                raise NotFoundError(MessageCode.INGEST_CONNECTOR_NOT_FOUND)
            row = IngestOAuthGrant(
                org_id=grant.org_id,
                connector_id=connector.id,
                client_id=grant.client_id,
                client_name=grant.client_name[:100],
                client_registration=grant.client_registration,
                redirect_uri=grant.redirect_uri,
                approved_by_id=grant.approver_id,
                approved_at=grant.approved_at,
            )
            session.add(row)
            await session.flush()
            access, refresh = await _mint_pair(session, org_id=grant.org_id, grant_id=row.id)
            await audit.log(
                session,
                org_id=grant.org_id,
                actor_id=grant.approver_id,
                entity="ingest_connector",
                entity_id=connector.id,
                action="oauth_grant",
                diff={"grant_id": str(row.id), "client_id": grant.client_id},
            )
        return _response(access, refresh)

    async def refresh(self, *, client_id: str, refresh_token: str) -> TokenResponse | GrantRefusal:
        return await refresh(client_id=client_id, raw=refresh_token)


@dataclass(frozen=True, slots=True)
class _RefreshRow:
    token_id: uuid.UUID
    grant_id: uuid.UUID
    org_id: uuid.UUID
    connector_id: uuid.UUID
    acting_user_id: uuid.UUID
    client_id: str
    used_at: datetime.datetime | None
    expires_at: datetime.datetime
    grant_revoked_at: datetime.datetime | None
    connector_revoked_at: datetime.datetime | None


_INVALID = GrantRefusal("invalid_grant", "refresh token unknown, expired or revoked")


async def _find_refresh(session: AsyncSession, raw: str) -> _RefreshRow | None:
    for candidate, _ in keyed_secret.candidate_digests(raw, domain=_REFRESH_DOMAIN):
        row = (
            await session.execute(
                text("SELECT * FROM find_ingest_oauth_refresh(:h)"), {"h": candidate}
            )
        ).first()
        if row is not None and row[0] is not None:
            return _RefreshRow(*row)
    return None


async def refresh(*, client_id: str, raw: str) -> TokenResponse | GrantRefusal:
    """``grant_type=refresh_token``. The client has already authenticated (a
    confidential client proved its secret in ``oauth.flow``); this checks the
    token is this client's, consumes it and returns a new pair.

    A refusal is RETURNED, not raised, and that is load-bearing: revoking a
    grant on a replayed token must commit even though the answer is an error."""
    if not is_refresh_token(raw):
        return _INVALID
    async with admin_session() as session:
        found = await _find_refresh(session, raw)
        # Expiry is compared on the database's clock, in the lookup.
        if (
            found is None
            or found.grant_revoked_at is not None
            or found.connector_revoked_at is not None
        ):
            return _INVALID
        if not secrets.compare_digest(found.client_id.encode(), client_id.encode()):
            # Not a reuse signal: a client presenting another client's token
            # proves nothing about who else holds it, only that this one may
            # not use it.
            return GrantRefusal("invalid_grant", "refresh token was not issued to this client")
        async with as_tenant(session, org_id=found.org_id, user_id=found.acting_user_id):
            claimed = (
                await session.execute(
                    update(IngestOAuthToken)
                    .where(
                        IngestOAuthToken.id == found.token_id, IngestOAuthToken.used_at.is_(None)
                    )
                    .values(used_at=text("now()"))
                    .returning(IngestOAuthToken.used_at)
                )
            ).scalar_one_or_none()
            if claimed is None:
                used_at = (
                    await session.execute(
                        select(IngestOAuthToken.used_at).where(
                            IngestOAuthToken.id == found.token_id
                        )
                    )
                ).scalar_one()
                within_grace = (
                    used_at is not None
                    and (
                        await session.execute(
                            text("SELECT now() - :u < :g"),
                            {"u": used_at, "g": REFRESH_REUSE_GRACE},
                        )
                    ).scalar_one()
                )
                if not within_grace:
                    await _revoke(
                        session,
                        org_id=found.org_id,
                        grant_id=found.grant_id,
                        reason=GrantRevokedReason.refresh_reuse,
                    )
                    security_events.emit(
                        "ingest_oauth.refresh_reuse",
                        grant_id=str(found.grant_id),
                        connector_id=str(found.connector_id),
                        org_id=str(found.org_id),
                        client_id=client_id,
                    )
                    return _INVALID
            access, new_refresh = await _mint_pair(
                session, org_id=found.org_id, grant_id=found.grant_id
            )
        return _response(access, new_refresh)


async def _revoke(
    session: AsyncSession, *, org_id: uuid.UUID, grant_id: uuid.UUID, reason: GrantRevokedReason
) -> None:
    """Revoke the grant and delete every token it issued. The grant row stays:
    it is the record of who held what, and the settings show it as revoked."""
    await session.execute(
        update(IngestOAuthGrant)
        .where(
            IngestOAuthGrant.id == grant_id,
            IngestOAuthGrant.org_id == org_id,
            IngestOAuthGrant.revoked_at.is_(None),
        )
        .values(revoked_at=text("now()"), revoked_reason=reason.value)
    )
    await session.execute(delete(IngestOAuthToken).where(IngestOAuthToken.grant_id == grant_id))


# --- authentication -------------------------------------------------------------


async def authenticate_access(
    raw: str, *, client_ip: str | None = None
) -> ingest_connectors.AuthenticatedConnector | None:
    """Resolve an access token to the connector it delivers through, or
    ``None`` when it is unknown, expired, or its grant or connector is
    revoked. One refusal shape and one security event, as for the key."""
    if not is_access_token(raw):
        return None
    async with admin_session() as session:
        for candidate, _ in keyed_secret.candidate_digests(raw, domain=_ACCESS_DOMAIN):
            row = (
                await session.execute(
                    text(
                        "SELECT out_connector_id, out_org_id, out_acting_user_id, out_grant_id "
                        "FROM authenticate_ingest_oauth_access(:h)"
                    ),
                    {"h": candidate},
                )
            ).first()
            if row is not None and row[0] is not None:
                return ingest_connectors.AuthenticatedConnector(
                    connector_id=row[0], org_id=row[1], acting_user_id=row[2]
                )
    security_events.emit("ingest_oauth.auth_failed", ip=client_ip)
    return None


# --- management (the settings) --------------------------------------------------


async def list_grants(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, connector_id: uuid.UUID
) -> list[IngestOAuthGrant]:
    """The grants of a connector the actor may manage, newest first,
    revoked ones included: the record of who held what outlives the grant."""
    await ingest_connectors.get_manageable(
        session, org_id=org_id, actor_id=actor_id, connector_id=connector_id
    )
    rows = await session.execute(
        select(IngestOAuthGrant)
        .where(IngestOAuthGrant.org_id == org_id, IngestOAuthGrant.connector_id == connector_id)
        .order_by(IngestOAuthGrant.approved_at.desc())
    )
    return list(rows.scalars().all())


async def revoke_grant(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    connector_id: uuid.UUID,
    grant_id: uuid.UUID,
) -> IngestOAuthGrant:
    """A person revokes one grant. Idempotent: revoking a revoked grant
    returns it as it is, with the reason it was first revoked for."""
    await ingest_connectors.get_manageable(
        session, org_id=org_id, actor_id=actor_id, connector_id=connector_id
    )
    row = (
        await session.execute(
            select(IngestOAuthGrant).where(
                IngestOAuthGrant.id == grant_id,
                IngestOAuthGrant.org_id == org_id,
                IngestOAuthGrant.connector_id == connector_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(MessageCode.INGEST_OAUTH_GRANT_NOT_FOUND)
    if row.revoked_at is None:
        await _revoke(session, org_id=org_id, grant_id=row.id, reason=GrantRevokedReason.person)
        await audit.log(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="ingest_connector",
            entity_id=connector_id,
            action="oauth_grant_revoke",
            diff={"grant_id": str(row.id)},
        )
        await session.refresh(row)
    return row


async def revoke_for_client(session: AsyncSession, *, org_id: uuid.UUID, client_id: str) -> int:
    """Revoke every live grant of this workspace issued to ``client_id``:
    the client is being removed. Returns how many."""
    ids = (
        (
            await session.execute(
                select(IngestOAuthGrant.id).where(
                    IngestOAuthGrant.org_id == org_id,
                    IngestOAuthGrant.client_id == client_id,
                    IngestOAuthGrant.revoked_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    for gid in ids:
        await _revoke(
            session, org_id=org_id, grant_id=gid, reason=GrantRevokedReason.client_removed
        )
    return len(ids)


async def connector_for_consent(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, connector_id: uuid.UUID
) -> IngestConnector:
    """The connector a person chose on the consent page, if they may grant
    it: live, in the workspace they are in, and writing as THEM. An owner may
    manage another member's connector but not hand a client the right to
    write as that member; anything else reads as absent."""
    row = await ingest_connectors.get_manageable(
        session, org_id=org_id, actor_id=actor_id, connector_id=connector_id
    )
    if row.acting_user_id != actor_id:
        raise NotFoundError(MessageCode.INGEST_CONNECTOR_NOT_FOUND)
    if row.revoked_at is not None:
        raise ConflictError(MessageCode.INGEST_CONNECTOR_REVOKED)
    return row


__all__ = [
    "ACCESS_PREFIX",
    "ACCESS_TTL",
    "REFRESH_PREFIX",
    "REFRESH_REUSE_GRACE",
    "REFRESH_TTL",
    "IngestGrantIssuer",
    "authenticate_access",
    "connector_for_consent",
    "is_access_token",
    "is_refresh_token",
    "list_grants",
    "refresh",
    "revoke_for_client",
    "revoke_grant",
]
