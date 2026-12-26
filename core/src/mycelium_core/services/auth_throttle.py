"""Throttle on the auth routes a caller reaches before it holds any credential
(tasks 00e6eb46 and 199d282a, docs/adr/0128).

Three bounds.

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

Per recipient, on the mails these routes send (the verification of a signup
and its resend, password reset): the request is charged to the address typed
before anything looks the address up, and past the budget it is refused with
the same ``auth.rate_limited``, whether or not an account has the address. The
refusal is said rather than hidden: a reset link lives 30 minutes and the
window an hour, so a person past the budget may hold no link that still works,
and an answer that looked like a sent mail would leave them waiting for it.

Per claimed identity, on password logins: every attempt is admitted and charged
before the password is checked, atomically under a row lock, so a burst of
parallel attempts cannot all slip in before the first failure is written; a
login that issues a session clears the charge. The first
``auth_login_free_failures`` attempts cost nothing, each later one sets a wait
before the next (base x 2^(n - free), at most
``auth_login_delay_max_seconds``), answered with ``auth.login_delayed`` and the
seconds left, and at ``auth_login_failure_limit`` the client is refused with
``auth.login_needs_known_device`` until the address signs in from a trusted
device or its password is reset. A trusted device that reaches the limit on its
own count is a client like any other: it spends the address's schedule until a
session, or a new password, gives it its own back. The bucket is the address as
typed, whether or not an account has it, so an unknown address and a known one
answer alike; a client presenting a device token of the account the address
belongs to (``device_trust``) is charged to its own device bucket instead, so
an attacker filling the address's count slows every unrecognised client and
none of the owner's devices. A wrong second factor is a failure like a wrong
password, and so is a wrong code to turn the second factor off
(``mfa.disable``): only a session clears.

Storage: ``auth_throttle`` for the first two, one row per bucket, deleted once
its window (``auth_throttle_window_seconds``) has ended; ``auth_login_failures``
for the third, one row per address or device, deleted
``auth_login_failure_memory_seconds`` after its last charge. Both are keyed by
the SHA-256 of the bucket's kind and key, so no address and no mail address
is stored in clear, and both are swept by the next write. Those are the
retention bounds, decided in tasks 00e6eb46 and 199d282a on 2026-12-18 at
Angelo's request, and there is nothing of a person's to erase beyond them.

What this does not protect against: a source spread over many origins (a
botnet, a pool of residential proxies) sees one origin's budget per address,
which is what the per-identity schedule is for, and that schedule still admits
about a hundred guesses a day against one address until its limit. Everyone
behind one address shares its origin budgets, as everyone behind one NAT does.
Whoever names an address can spend its mail budget, and its owner then gets no
verification or reset mail until the window ends; their known devices and open
sessions are untouched. Addresses a provider delivers to one mailbox
(``name+tag@``) are as many recipients. A person on a device the account has
never seen waits like an attacker would, and past the limit resets the password
to get in. The digest is not a secret: an IPv4 address can be recovered from
its digest by trying all of them, so the digest keeps the tables from being
read at a glance, and the retention is what bounds the exposure. The fixed
window lets a caller spend up to twice an origin budget across a window
boundary.

The origin counter mirrors the per-issuer-key one in ``mycelium_api.rate_limit``
and is kept apart from it on purpose: that one runs in the request's tenant
transaction, rolls its charge back with a failed request, and lives in a
table tied to the key by a cascading foreign key; this one runs before any
tenant exists and must commit a failed request's charge.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import math
import uuid
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core import security_events
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session
from mycelium_core.device_trust import Device
from mycelium_core.errors import QuotaExceededError
from mycelium_core.i18n import MessageCode


class AuthRouteClass(StrEnum):
    """What one request of an open auth route costs: an account row, an
    outbound mail, a password hash check, or a lookup of a presented token."""

    account = "account"
    mail = "mail"
    password = "password"  # noqa: S105 -- a route class name, not a credential
    token = "token"  # noqa: S105 -- a route class name, not a credential
    #: Another installation presents a pairing code (docs/adr/0130).
    report_pair = "report_pair"
    #: Another installation's signed call, charged before its signature is
    #: checked, so a flood of forged tokens is bounded too.
    report_signed = "report_signed"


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
        case AuthRouteClass.report_pair:
            return s.auth_throttle_report_pair_per_origin
        case AuthRouteClass.report_signed:
            return s.auth_throttle_report_signed_per_origin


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


async def charge_pairing_failure() -> bool:
    """Count one wrong pairing code, whatever its origin; True once the
    hour's failures reach ``report_pairing_failures_per_hour``, when the
    caller voids every pending code. Committed on its own, so the failure
    counts although the request that made it is refused."""
    budget = get_settings().report_pairing_failures_per_hour
    over = await _charge(_bucket("report_pairing_failures", "all")) >= budget
    if over:
        security_events.emit("report_intake.pairing_codes_voided", limit=budget)
    return over


async def charge_recipient(address: str) -> None:
    """Charge one auth mail to ``address`` as typed, or refuse it. Call it
    before looking the address up, so that the refusal says nothing of
    whether an account has it."""
    budget = get_settings().auth_throttle_mail_per_recipient
    bucket = _bucket("recipient", address.strip().lower())
    if await _charge(bucket) > budget:
        security_events.emit("auth.recipient_rate_limited", bucket=bucket[:16], limit=budget)
        raise QuotaExceededError(MessageCode.AUTH_RATE_LIMITED)


_LOGIN_SWEEP = text(
    "DELETE FROM auth_login_failures WHERE last_failure_at < now() - make_interval(secs => :memory)"
)
# One statement makes the row or finds it, locks it and reads it. The update
# that changes nothing is what locks: an insert that did nothing on conflict,
# followed by a select for update, left a moment in which another login's
# ``clear_login`` could delete the row, and the select then found none.
_LOGIN_LOCK = text(
    "INSERT INTO auth_login_failures AS f (bucket, failures, last_failure_at)"
    " VALUES (:b, 0, now())"
    " ON CONFLICT (bucket) DO UPDATE SET failures = f.failures"
    " RETURNING failures, not_before, now() AS at"
)
_LOGIN_CHARGE = text(
    "UPDATE auth_login_failures SET failures = :n, last_failure_at = now(),"
    " not_before = :not_before WHERE bucket = :b"
)
_LOGIN_CLEAR = text("DELETE FROM auth_login_failures WHERE bucket = ANY(:bs)")


@dataclass(frozen=True, slots=True)
class LoginAccount:
    """What the schedule needs to know of the account an address has."""

    user_id: uuid.UUID
    password_hash: str


def login_buckets(
    *, email: str, account: LoginAccount | None, device: Device | None
) -> tuple[str, ...]:
    """The buckets a login attempt may be charged to, in order: the device's
    own when a device of this account is presented, then the address's. A
    device token of another account, or for an address with no account, is
    ignored: that client is unrecognised for this address.

    The device's bucket is named with the password in force, so a new password
    starts every device of the account afresh in the commit that sets it: the
    failures were against a password that no longer exists. The alternative, a
    column naming the account so that a reset can delete its devices' rows,
    would tie a person to a table that today holds only digests."""
    identity = identity_bucket(email)
    if device is not None and account is not None and device.user_id == account.user_id:
        return _bucket("login:device", f"{device.nonce}\x00{account.password_hash}"), identity
    return (identity,)


def _wait_after(failures: int) -> dt.timedelta | None:
    s = get_settings()
    if failures < s.auth_login_free_failures:
        return None
    exponent = min(failures - s.auth_login_free_failures, 62)
    seconds = min(s.auth_login_delay_base_seconds * 2**exponent, s.auth_login_delay_max_seconds)
    return dt.timedelta(seconds=seconds)


async def admit_login(*buckets: str) -> None:
    """Admit and charge one password attempt to the first of ``buckets`` that
    is below the failure limit, or refuse it. The charge commits whatever the
    attempt turns out to be; a session issued afterwards clears it
    (``clear_login``). Like ``_charge``, never call it while holding a
    session.

    Each bucket is tried in a transaction of its own: holding the device's row
    while waiting for the address's could deadlock with a ``clear_login``
    that deletes both."""
    for bucket in buckets:
        if await _admit_to(bucket):
            return
    security_events.emit("auth.login_needs_known_device", bucket=buckets[-1][:16])
    raise QuotaExceededError(MessageCode.AUTH_LOGIN_NEEDS_KNOWN_DEVICE)


async def _admit_to(bucket: str) -> bool:
    """False when ``bucket`` is at the failure limit."""
    s = get_settings()
    async with admin_session() as session:
        await session.execute(_LOGIN_SWEEP, {"memory": s.auth_login_failure_memory_seconds})
        failures, not_before, at = (await session.execute(_LOGIN_LOCK, {"b": bucket})).one()
        if failures >= s.auth_login_failure_limit:
            return False
        if not_before is not None and not_before > at:
            retry_after = math.ceil((not_before - at).total_seconds())
            raise QuotaExceededError(MessageCode.AUTH_LOGIN_DELAYED, retry_after=retry_after)
        wait = _wait_after(failures + 1)
        await session.execute(
            _LOGIN_CHARGE,
            {"b": bucket, "n": failures + 1, "not_before": at + wait if wait else None},
        )
    return True


async def clear_login(session: AsyncSession, *buckets: str) -> None:
    """Forget the charges of a login that issued a session, or of an address
    whose password was just reset. Runs in the caller's session, so the
    charges go if and only if that session or that password is committed."""
    await session.execute(_LOGIN_CLEAR, {"bs": list(buckets)})


def identity_bucket(email: str) -> str:
    return _bucket("login:identity", email.strip().lower())


__all__ = [
    "AuthRouteClass",
    "LoginAccount",
    "admit_login",
    "charge_origin",
    "charge_recipient",
    "clear_login",
    "identity_bucket",
    "login_buckets",
]
