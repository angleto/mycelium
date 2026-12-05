"""Signed OAuth state token (epic #125 P1).

The state shuttled through Google's OAuth flow must bind the
authenticated user/org back to the callback (which arrives without our
auth context) and resist CSRF. The token is self-contained
(``mycelium_core.signed_state``): a base64url JSON payload + HMAC-SHA256
over it, keyed by ``MYCELIUM_SECRET_KEY``. No DB
or Redis hit, but tamper-evident: the callback verifies the signature
and the freshness window before doing anything.

Format (compact, URL-safe):
    <b64url(payload_json)>.<b64url(hmac)>

The payload carries: user_id, org_id, scope, nonce, exp (unix seconds).
"""

from __future__ import annotations

import dataclasses
import secrets
import uuid

from mycelium_core import signed_state
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode

# State is single-use-ish (the user just clicks once); 10 minutes is the
# canonical window across OAuth providers. Short on purpose: a stale
# state means the user got distracted; they restart the flow.
DEFAULT_TTL_SECONDS = 600


@dataclasses.dataclass(frozen=True)
class OAuthState:
    user_id: uuid.UUID
    org_id: uuid.UUID
    scope: str  # gmail | calendar | both
    nonce: str
    exp: int  # unix seconds (UTC)


def issue_state(
    *,
    user_id: uuid.UUID,
    org_id: uuid.UUID,
    scope: str,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> str:
    """Mint a signed state token for the OAuth start request."""
    return signed_state.issue(
        {"u": str(user_id), "o": str(org_id), "s": scope, "n": secrets.token_urlsafe(12)},
        ttl_seconds=ttl_seconds,
    )


def verify_state(token: str) -> OAuthState:
    """Verify the signature, the freshness window, and unpack the
    payload. Raises ``DomainError(OAUTH_STATE_INVALID)`` on any failure
    (single error code: do not leak whether the cause was a bad
    signature, a malformed token, or an expired window)."""
    payload = signed_state.verify(token)
    try:
        return OAuthState(
            user_id=uuid.UUID(payload["u"]),
            org_id=uuid.UUID(payload["o"]),
            scope=str(payload["s"]),
            nonce=str(payload["n"]),
            exp=int(payload["e"]),
        )
    except (KeyError, ValueError, TypeError) as exc:
        raise DomainError(MessageCode.OAUTH_STATE_INVALID) from exc
