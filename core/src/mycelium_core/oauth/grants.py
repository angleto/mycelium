"""What the authorization flow hands a credential issuer, and what it gets back
(ADR-0069, ADR-0091).

These are values with no behaviour, in a module of their own so that an issuer
living in a service (``services/ingest_oauth.py``) and the dispatcher that
installs it (``oauth.issuance``) can both name them without importing each
other.
"""

from __future__ import annotations

import datetime
import uuid
from dataclasses import dataclass
from enum import StrEnum

#: The one scope an ingest grant carries, and what a client asks for to get
#: one. Not in the MCP scope catalogue: it is not a permission an AI assistant
#: can hold, it is what an inbound connector does.
INGEST_SCOPE = "ingest:deliver"

#: The resource an ingest grant is for, relative to the issuer: the delivery
#: endpoint. A client names ``{issuer}/api/v1/ingest`` as its RFC 8707
#: resource, and its RFC 9728 metadata lives under this path.
INGEST_RESOURCE_PATH = "api/v1/ingest"


class ConsentPurpose(StrEnum):
    """What an approved consent becomes. Decided at /authorize from the
    requested scope, stored on the request, and the key the issuer is chosen
    by. A closed set: an unknown purpose has no issuer and fails."""

    #: An AI assistant with the scope the person picked (ADR-0069).
    assistant = "assistant"
    #: A grant on an inbound connector the person chose (ADR-0091).
    ingest = "ingest"


@dataclass(frozen=True)
class TokenResponse:
    """RFC 6749 §5.1. Built by the issuer, serialised by the endpoint."""

    access_token: str
    expires_in: int | None
    scope: tuple[str, ...]
    token_type: str = "Bearer"  # noqa: S105 (the token type's name)
    refresh_token: str | None = None

    def body(self) -> dict[str, object]:
        out: dict[str, object] = {
            "access_token": self.access_token,
            "token_type": self.token_type,
            "scope": " ".join(sorted(self.scope)),
        }
        if self.expires_in is not None:
            out["expires_in"] = self.expires_in
        if self.refresh_token is not None:
            out["refresh_token"] = self.refresh_token
        return out


@dataclass(frozen=True)
class GrantRefusal:
    """An exchange that produced nothing. ``error`` is the RFC 6749 §5.2
    code the token endpoint answers with; ``description`` is for the
    client's developer, never shown to a person."""

    error: str
    description: str


@dataclass(frozen=True)
class ApprovedConsent:
    """A person approved a consent request, and its code was redeemed."""

    request_id: uuid.UUID
    client_id: str
    org_id: uuid.UUID
    approver_id: uuid.UUID
    label: str
    scope: tuple[str, ...]
    # Provenance, recorded with the credential.
    client_name: str
    client_registration: str
    redirect_uri: str
    approved_at: datetime.datetime
    purpose: ConsentPurpose = ConsentPurpose.assistant
    #: The connector the person chose; set exactly when ``purpose`` is ingest.
    ingest_connector_id: uuid.UUID | None = None


@dataclass(frozen=True)
class ClientAuthenticated:
    """A consent client that holds a secret proved it. Grants nothing by
    itself: the code or the refresh token it presents still has to."""

    client_id: str


@dataclass(frozen=True)
class PreauthorizedCredential:
    """A pre-authorized client proved its secret; the credential exists."""

    raw_secret: str
    scope: tuple[str, ...]


__all__ = [
    "INGEST_RESOURCE_PATH",
    "INGEST_SCOPE",
    "ApprovedConsent",
    "ClientAuthenticated",
    "ConsentPurpose",
    "GrantRefusal",
    "PreauthorizedCredential",
    "TokenResponse",
]
