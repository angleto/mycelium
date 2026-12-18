"""Throttle on the auth routes a caller reaches before it holds any credential
(task 00e6eb46).

Two bounds, one counter.

Per network origin, per route class: every open ``/auth`` route charges its
class once per request, before it does any work, and a request past the
class budget is refused with ``auth.rate_limited`` (429). The charge commits
in a transaction of its own, so a request that then fails (a wrong password,
an address already taken) still counts: those are the requests the bound
exists for. The origin is the bucket ``oauth.origin.origin_bucket`` makes of
the trusted-proxy-aware client address, so one IPv4 address or one IPv6 /48
is one origin. A request the server cannot attribute (a forwarding chain with
no configured trusted proxy) shares one bucket with every other such request:
a misconfigured proxy chain then shows up as refusals, never as a silent
absence of any bound.

Per recipient, on the mails these routes send (verification resend, password
reset): past the budget no mail leaves, and the route answers exactly as it
does when it sends one. The owner of the address is not denied anything, since
the address already holds that many valid links, and the answer does not tell
whether the address belongs to an account. A per-recipient bound that refused
would be a denial an attacker could aim at a person by naming them.

Storage: ``auth_throttle``, one row per bucket, keyed by the SHA-256 of the
bucket's kind and key, so no address and no mail address is stored in clear.
Every charge first deletes the rows whose window has ended, so a row lives at
most one window (``auth_throttle_window_seconds``) past its last charge. That
is the retention bound, decided in task 00e6eb46 on 2026-12-18 at Angelo's
request to close the open signup's gap, and there is nothing of a person's to
erase beyond it.

What this does not protect against: a source spread over many origins (a
botnet, a pool of residential proxies) sees one origin's budget per address,
which is why the per-account login lockout and the per-recipient mail bound
exist beside it. Everyone behind one address shares its budgets, as everyone
behind one NAT does. The digest is not a secret: an IPv4 address can be
recovered from its digest by trying all of them, so the digest keeps the
table from being read at a glance, and the one-window retention is what
bounds the exposure. The fixed window lets a caller spend up to twice a
budget across a window boundary.

The counter mirrors the per-issuer-key one in ``mycelium_api.rate_limit`` and
is kept apart from it on purpose: that one runs in the request's tenant
transaction, rolls its charge back with a failed request, and lives in a
table tied to the key by a cascading foreign key; this one runs before any
tenant exists and must commit a failed request's charge.
"""

from __future__ import annotations

import hashlib
from enum import StrEnum

from sqlalchemy import text

from mycelium_core import security_events
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session
from mycelium_core.errors import QuotaExceededError
from mycelium_core.i18n import MessageCode


class AuthRouteClass(StrEnum):
    """What one request of an open auth route costs: an account row, an
    outbound mail, a password hash check, or a lookup of a presented token."""

    account = "account"
    mail = "mail"
    password = "password"  # noqa: S105 -- a route class name, not a credential
    token = "token"  # noqa: S105 -- a route class name, not a credential


_UNATTRIBUTED = "unattributed"

_SWEEP = text("DELETE FROM auth_throttle WHERE window_start < now() - make_interval(secs => :w)")

_CHARGE = text(
    """
    INSERT INTO auth_throttle (bucket, window_start, count)
    VALUES (:b, now(), 1)
    ON CONFLICT (bucket) DO UPDATE SET
      window_start = CASE
        WHEN auth_throttle.window_start < now() - make_interval(secs => :w)
        THEN now() ELSE auth_throttle.window_start END,
      count = CASE
        WHEN auth_throttle.window_start < now() - make_interval(secs => :w)
        THEN 1 ELSE auth_throttle.count + 1 END
    RETURNING count
    """
)


def _bucket(kind: str, key: str) -> str:
    return hashlib.sha256(f"{kind}\x00{key}".encode()).hexdigest()


def _origin_budget(route_class: AuthRouteClass) -> int:
    s = get_settings()
    match route_class:
        case AuthRouteClass.account:
            return s.auth_throttle_account_per_origin
        case AuthRouteClass.mail:
            return s.auth_throttle_mail_per_origin
        case AuthRouteClass.password:
            return s.auth_throttle_password_per_origin
        case AuthRouteClass.token:
            return s.auth_throttle_token_per_origin


async def _charge(bucket: str) -> int:
    """Commits on a connection of its own: never call it while holding a
    session, or concurrent callers can exhaust the pool waiting for it."""
    window = get_settings().auth_throttle_window_seconds
    async with admin_session() as session:
        await session.execute(_SWEEP, {"w": window})
        count: int = (await session.execute(_CHARGE, {"b": bucket, "w": window})).scalar_one()
    return count


async def charge_origin(route_class: AuthRouteClass, *, origin: str | None) -> None:
    """Charge one request of ``route_class`` to ``origin`` (an origin bucket,
    or None when the request could not be attributed), or refuse it."""
    key = origin or _UNATTRIBUTED
    budget = _origin_budget(route_class)
    if await _charge(_bucket(f"origin:{route_class.value}", key)) > budget:
        security_events.emit(
            "auth.origin_rate_limited",
            route_class=route_class.value,
            origin=key,
            limit=budget,
        )
        raise QuotaExceededError(MessageCode.AUTH_RATE_LIMITED)


async def admit_mail(*, recipient: str) -> bool:
    """Charge one auth mail to ``recipient``; False means it must not be sent,
    and the caller answers as if it had been."""
    budget = get_settings().auth_throttle_mail_per_recipient
    bucket = _bucket("recipient", recipient.strip().lower())
    if await _charge(bucket) > budget:
        security_events.emit("auth.recipient_mail_capped", bucket=bucket[:16], limit=budget)
        return False
    return True


__all__ = ["AuthRouteClass", "admit_mail", "charge_origin"]
