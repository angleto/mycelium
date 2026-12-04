"""Signed, short-lived OAuth ``state`` values, for the flows where Mycelium is
the OAuth CLIENT (Google, remote MCP servers).

The state travels through someone else's authorization server and comes back
on a public callback that carries no session, so it has to name what the
callback acts on (a person, a workspace, a pending connection) and prove the
server minted it. Format, compact and URL-safe::

    <b64url(payload_json)>.<b64url(hmac_sha256(payload_json))>

keyed by ``MYCELIUM_SECRET_KEY``, with the expiry inside the signed payload.
No database read is needed to reject a forged or stale one.

What this does not do: make a state single-use. A callback that must act once
pairs the state with something it consumes (the MCP connection flow consumes
a nonce stored on the pending row). Nor does it hide the payload: it is
signed, not encrypted, so it never carries a secret (a PKCE verifier stays on
the server).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

from mycelium_core.config import get_settings
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode

_EXPIRY = "e"


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def _sign(payload: bytes) -> bytes:
    return hmac.new(get_settings().secret_key.encode("utf-8"), payload, hashlib.sha256).digest()


def issue(payload: dict[str, Any], *, ttl_seconds: int) -> str:
    """Sign ``payload`` (JSON-serialisable, without the key ``e``) with an
    expiry ``ttl_seconds`` from now."""
    if _EXPIRY in payload:
        raise ValueError("the key 'e' is reserved for the expiry")
    body = {**payload, _EXPIRY: int(time.time()) + int(ttl_seconds)}
    raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
    return f"{_b64url_encode(raw)}.{_b64url_encode(_sign(raw))}"


def verify(token: str) -> dict[str, Any]:
    """The payload of a state this server signed and that has not expired,
    its expiry (unix seconds) under the key ``e``. Every failure is
    ``OAUTH_STATE_INVALID``: a caller is not told whether the signature, the
    shape or the clock refused it."""
    try:
        body_b64, sig_b64 = token.split(".", 1)
        raw = _b64url_decode(body_b64)
        sig = _b64url_decode(sig_b64)
    except (ValueError, UnicodeDecodeError) as exc:
        raise DomainError(MessageCode.OAUTH_STATE_INVALID) from exc
    if not hmac.compare_digest(sig, _sign(raw)):
        raise DomainError(MessageCode.OAUTH_STATE_INVALID)
    try:
        payload = json.loads(raw.decode("utf-8"))
        exp = int(payload[_EXPIRY])
    except (KeyError, ValueError, TypeError, AttributeError, UnicodeDecodeError) as exc:
        raise DomainError(MessageCode.OAUTH_STATE_INVALID) from exc
    if not isinstance(payload, dict) or exp <= int(time.time()):
        raise DomainError(MessageCode.OAUTH_STATE_INVALID)
    return payload


__all__ = ["issue", "verify"]
