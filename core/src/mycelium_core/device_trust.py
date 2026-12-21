"""The token a client receives when a session of an account opens on it, and
presents at its next login to that account (task 199d282a, docs/adr/0128).

It says one thing: this client has been let into this account before, by the
password or by the link mailed to its address. A login that presents it is
counted against the device rather than against the address typed, so an
attacker who fills the address's failures slows down every unrecognised client
and leaves the owner's devices alone.

Format: ``dt1.<user id hex>.<nonce hex>.<mac hex>``, the MAC an HMAC-SHA256 over
the first three fields under a key derived from ``jwt_secret``. Nothing is
stored on the server: the nonce names the device's own failure bucket.

What it does not protect against. It grants nothing by itself: the password
(and the second factor, when the account has one) is checked as on any other
login, so a stolen token buys only the device's own failure budget, which runs
on the same schedule as the address's and starts again with a new password. It
is not revocable one by one: rotating ``jwt_secret`` voids every token at once,
and those clients fall back to the address's schedule. It does not bind to the
client's hardware: whoever holds the string is the device.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass

from mycelium_core.config import get_settings

_PREFIX = "dt1"
_KEY_LABEL = b"mycelium/device-trust/v1"


@dataclass(frozen=True, slots=True)
class Device:
    user_id: uuid.UUID
    nonce: str


def _key() -> bytes:
    return hmac.new(get_settings().jwt_secret.encode(), _KEY_LABEL, hashlib.sha256).digest()


def _mac(payload: str) -> str:
    return hmac.new(_key(), payload.encode(), hashlib.sha256).hexdigest()


def mint(user_id: uuid.UUID) -> str:
    payload = f"{_PREFIX}.{user_id.hex}.{secrets.token_hex(16)}"
    return f"{payload}.{_mac(payload)}"


def read(token: str | None) -> Device | None:
    """The device a token names, or None for anything that is not a token
    this server minted: a client presenting garbage is an unrecognised
    client, not an error. A minted token is ASCII, and ``compare_digest``
    raises on text that is not."""
    if not token or not token.isascii():
        return None
    parts = token.split(".")
    if len(parts) != 4 or parts[0] != _PREFIX:
        return None
    payload = ".".join(parts[:3])
    if not hmac.compare_digest(_mac(payload), parts[3]):
        return None
    try:
        return Device(user_id=uuid.UUID(hex=parts[1]), nonce=parts[2])
    except ValueError:
        return None


__all__ = ["Device", "mint", "read"]
