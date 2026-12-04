"""Credential issuance: what a successful exchange produces (ADR-0069, ADR-0091).

The authorization flow ends with a GRANT -- a person's approval of a consent
request, or a pre-authorized client that proved its secret -- and hands it to
a ``CredentialIssuer``, which turns it into the token response. The flow does
not know what a token is, and the issuer does not know how the grant was
obtained or which client strategy produced it.

The installed issuer is a ``PurposeIssuer``: it hands each approval to the
issuer of its PURPOSE (``grants.ConsentPurpose``), decided at /authorize from
the requested scope.

``assistant``  ``AssistantBearerIssuer`` returns an AI assistant's
               ``mycelium_at_`` bearer: for an approval it creates the
               assistant and its first token as the approver, in the
               workspace they approved in; for a pre-authorized assistant it
               returns the secret the client already holds. No refresh: the
               bearer lives as long as the assistant's token does.
``ingest``     ``IngestGrantIssuer`` (``services/ingest_oauth.py``) creates a
               grant on the connector the person chose and returns a one-hour
               access token with a rotating refresh token.

A refresh (``grant_type=refresh_token``) is routed by the token's own prefix
to the issuer that recognises it; a token no issuer recognises is refused.
"""

from __future__ import annotations

import datetime
from typing import Protocol

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.db import as_tenant
from mycelium_core.models.ai_assistant_oauth_grant import AiAssistantOAuthGrant
from mycelium_core.models.oauth_authorization_request import OAuthAuthorizationRequest
from mycelium_core.oauth.grants import (
    ApprovedConsent,
    ConsentPurpose,
    GrantRefusal,
    PreauthorizedCredential,
    TokenResponse,
)
from mycelium_core.services import ai_assistants, ingest_oauth

# What an assistant created through OAuth carries in ``provider``: a machine
# value for filtering, not prose. The person's label is the name.
OAUTH_PROVIDER = "oauth"

# The legacy bearer is long-lived and has no expiry the client could act on;
# a nominal year is what the connector flow always answered, kept so the
# pre-authorized path is byte-for-byte what it was.
_PREAUTHORIZED_NOMINAL_EXPIRES_IN = 31536000


class CredentialIssuer(Protocol):
    async def issue(
        self, session: AsyncSession, grant: ApprovedConsent | PreauthorizedCredential
    ) -> TokenResponse: ...

    async def refresh(self, *, client_id: str, refresh_token: str) -> TokenResponse | GrantRefusal:
        """``grant_type=refresh_token``, after the client authenticated. A
        refusal is returned, never raised: it may carry a write that must
        commit (revoking a grant whose refresh token was replayed)."""
        ...


_NO_REFRESH = GrantRefusal("invalid_grant", "refresh token unknown, expired or revoked")


class AssistantBearerIssuer:
    async def refresh(self, *, client_id: str, refresh_token: str) -> TokenResponse | GrantRefusal:
        # An assistant's bearer has no refresh token; one presented here is
        # not one this issuer gave out.
        return _NO_REFRESH

    async def issue(
        self, session: AsyncSession, grant: ApprovedConsent | PreauthorizedCredential
    ) -> TokenResponse:
        if isinstance(grant, PreauthorizedCredential):
            return TokenResponse(
                access_token=grant.raw_secret,
                expires_in=_PREAUTHORIZED_NOMINAL_EXPIRES_IN,
                scope=grant.scope,
            )
        # The caller holds a code and nothing else, so the session carries no
        # tenant. The window is opened as the approver, read from the stored
        # request, never from the call; ``create_assistant`` checks their
        # role again now, so a role taken away since the approval stops it.
        async with as_tenant(session, org_id=grant.org_id, user_id=grant.approver_id):
            created = await ai_assistants.create_assistant(
                session,
                org_id=grant.org_id,
                actor_id=grant.approver_id,
                label=grant.label,
                scope=list(grant.scope),
                provider=OAUTH_PROVIDER,
            )
            # Who holds this bearer, recorded where the assistant lives and
            # for as long as it does (the request row is swept after a week).
            session.add(
                AiAssistantOAuthGrant(
                    assistant_id=created.assistant.id,
                    org_id=grant.org_id,
                    client_id=grant.client_id,
                    client_registration=grant.client_registration,
                    client_name=grant.client_name,
                    redirect_uri=grant.redirect_uri,
                    approved_by_id=grant.approver_id,
                    approved_at=grant.approved_at,
                )
            )
            await session.flush()
        await session.execute(
            update(OAuthAuthorizationRequest)
            .where(OAuthAuthorizationRequest.id == grant.request_id)
            .values(assistant_id=created.assistant.id)
        )
        expires_in = None
        if created.token_expires_at is not None:
            remaining = created.token_expires_at - datetime.datetime.now(tz=datetime.UTC)
            expires_in = max(0, int(remaining.total_seconds()))
        return TokenResponse(
            access_token=created.raw_secret,
            expires_in=expires_in,
            scope=tuple(created.assistant.scope_list()),
        )


class PurposeIssuer:
    """Dispatch by purpose. Not a strategy switch in the flow: the flow calls
    one issuer, and which kind of credential an approval becomes is decided
    here, from what the stored request says it was for."""

    def __init__(
        self, *, assistant: CredentialIssuer, ingest: ingest_oauth.IngestGrantIssuer
    ) -> None:
        self._assistant = assistant
        self._ingest = ingest

    async def issue(
        self, session: AsyncSession, grant: ApprovedConsent | PreauthorizedCredential
    ) -> TokenResponse:
        if isinstance(grant, ApprovedConsent) and grant.purpose is ConsentPurpose.ingest:
            return await self._ingest.issue(session, grant)
        return await self._assistant.issue(session, grant)

    async def refresh(self, *, client_id: str, refresh_token: str) -> TokenResponse | GrantRefusal:
        if self._ingest.claims_refresh(refresh_token):
            return await self._ingest.refresh(client_id=client_id, refresh_token=refresh_token)
        return _NO_REFRESH


_issuer: CredentialIssuer = PurposeIssuer(
    assistant=AssistantBearerIssuer(), ingest=ingest_oauth.IngestGrantIssuer()
)


def credential_issuer() -> CredentialIssuer:
    return _issuer


def set_credential_issuer(issuer: CredentialIssuer) -> CredentialIssuer:
    """Install an issuer; returns the previous one so the caller can put it
    back. The seam a different token model plugs into."""
    global _issuer
    previous = _issuer
    _issuer = issuer
    return previous


__all__ = [
    "OAUTH_PROVIDER",
    "ApprovedConsent",
    "AssistantBearerIssuer",
    "CredentialIssuer",
    "GrantRefusal",
    "PreauthorizedCredential",
    "PurposeIssuer",
    "TokenResponse",
    "credential_issuer",
    "set_credential_issuer",
]
