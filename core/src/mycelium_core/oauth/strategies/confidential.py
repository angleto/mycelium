"""Strategy: confidential clients registered by hand (ADR-0091).

A server-side client -- a Zapier app, an n8n instance -- can keep a secret,
and a client that can should have to prove one: a code or a refresh token
stolen in transit is then worth nothing on its own. Ids carry the
``mycelium_cc_`` prefix, which is what ``claims`` reads, and live in the same
``oauth_clients`` table as the public ones (``services/oauth_clients.py``).

Consent is still required for every authorization, and PKCE is still
required: the secret adds to the public client's guarantees, it replaces none
of them. There is no dynamic registration for this kind: a secret is issued to
a person, in the settings, never to whoever asks.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import Settings
from mycelium_core.db import admin_session
from mycelium_core.oauth.grants import ClientAuthenticated
from mycelium_core.oauth.resolution import (
    AuthRefusal,
    ClientDescriptor,
    ResolveContext,
    TokenAuth,
)
from mycelium_core.services import oauth_clients as clients_svc


@dataclass(frozen=True)
class _SecretCheck:
    client_id: str

    async def authenticate(self, client_secret: str) -> ClientAuthenticated | AuthRefusal:
        async with admin_session() as session:
            ok = await clients_svc.verify_secret(
                session, client_id=self.client_id, client_secret=client_secret
            )
        if not ok:
            return AuthRefusal("client authentication failed")
        return ClientAuthenticated(client_id=self.client_id)


class ConfidentialClients:
    name = "confidential"
    token_auth = TokenAuth.client_secret
    requires_consent = True
    auth_methods: tuple[str, ...] = ("client_secret_basic", "client_secret_post")

    def enabled(self, settings: Settings) -> bool:
        # Hand-registered clients, public or confidential, are one feature
        # with one switch: a person wrote both kinds in the same screen.
        return settings.oauth_registered_clients_enabled

    def claims(self, client_id: str) -> bool:
        return clients_svc.is_confidential_client_id(client_id)

    async def resolve(self, client_id: str, context: ResolveContext) -> ClientDescriptor | None:
        async with admin_session() as session:
            row = await clients_svc.get_by_client_id(session, client_id=client_id)
        if row is None or row.client_secret_hash is None:
            return None
        return ClientDescriptor(
            kind=self.name,
            client_id=row.client_id,
            display_name=row.client_name,
            registration=row.registration,
            redirect_uris=tuple(row.redirect_uris),
            token_auth=self.token_auth,
            requires_consent=self.requires_consent,
            authenticator=_SecretCheck(client_id=row.client_id),
        )

    def metadata_fields(self, issuer: str, settings: Settings) -> Mapping[str, object]:
        return {}

    async def record_grant(self, session: AsyncSession, client_id: str) -> None:
        await clients_svc.mark_granted(session, client_id=client_id)


__all__ = ["ConfidentialClients"]
