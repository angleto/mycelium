"""Keyed hashing of long-lived bearer secrets: the one implementation.

Every credential family that Mycelium stores as a hash (issuer API keys,
payment-connector ingress keys, ingest-connector keys) stores
``HMAC-SHA256(pepper, domain || raw)``: deterministic, so the stored digest is
found by an indexed equality lookup, and keyed, so a database dump alone cannot
verify a guessed secret.

This module exists because the construction had been written twice (issuer keys
and payment connectors) and the two copies had already drifted: the issuer-key
copy honoured ``issuer_key_pepper_previous`` during a pepper rotation, the
payment-connector copy did not, so rotating the pepper would have silently
locked every payment connector out. A third family (ingest connectors) would
have been a third copy.

``domain`` separates the families under the one shared pepper: without it, a
string valid as one family's secret would hash to a valid digest of another.
The issuer-key family predates the separator and keeps the empty domain, because
changing it would invalidate every issued key; a new family MUST pass a domain.

What this does not protect against: a leak of the pepper together with the
database (the digests are then as good as the secrets), and a secret with low
entropy (the callers generate 32 random bytes; nothing here checks it).
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterable

from mycelium_core.config import get_settings


def _current_pepper() -> bytes:
    return get_settings().issuer_key_pepper.encode("utf-8")


def _previous_pepper() -> bytes | None:
    """The verify-only pepper of a rotation window, or None outside one."""
    prev = get_settings().issuer_key_pepper_previous
    return prev.encode("utf-8") if prev else None


def digest(raw: str, *, domain: bytes, pepper: bytes | None = None) -> bytes:
    """The stored form of ``raw``. New material is always hashed under the
    current pepper; pass ``pepper`` only to probe the previous one."""
    return hmac.new(
        pepper or _current_pepper(), domain + raw.encode("utf-8"), hashlib.sha256
    ).digest()


def candidate_digests(raw: str, *, domain: bytes) -> list[tuple[bytes, bool]]:
    """Every digest ``raw`` may be stored under right now, current pepper first.

    Each entry is ``(digest, under_previous_pepper)``. Outside a pepper rotation
    there is one entry; inside one there are two, and a caller that probes a
    table probes them in order and stops at the first hit.
    """
    out = [(digest(raw, domain=domain), False)]
    prev = _previous_pepper()
    if prev is not None:
        out.append((digest(raw, domain=domain, pepper=prev), True))
    return out


def matches(raw: str | None, stored: Iterable[bytes | None], *, domain: bytes) -> bool:
    """Constant-time check of ``raw`` against stored digests (current and
    grace), under the current and, during a rotation, the previous pepper.

    Every comparison runs; none short-circuits on a hit, so the time taken does
    not say which stored digest, if any, matched.
    """
    if not raw:
        return False
    stored_digests = [s for s in stored if s is not None]
    ok = False
    for candidate, _ in candidate_digests(raw, domain=domain):
        for s in stored_digests:
            if hmac.compare_digest(candidate, s):
                ok = True
    return ok


__all__ = ["candidate_digests", "digest", "matches"]
