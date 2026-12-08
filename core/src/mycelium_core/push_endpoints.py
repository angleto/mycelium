"""Which URLs a browser push subscription may name: a push service, nothing else.

A Web Push subscription (RFC 8030) is a URL the browser's push service hands
the browser, and the server POSTs every notification of the person to it. The
URL arrives in a request body, so without a rule it is a URL the caller
chose: it was, and a token presenting ``http://169.254.169.254/...`` had the
worker send each of the person's notifications to the cloud metadata address
(task fcdd05c4). Two rules close it, and this module is the first:

- the endpoint is an ``https`` URL on the default port, with no credentials in
  it, of one of the push services the browsers in use hand out endpoints on
  (:data:`PUSH_SERVICES`), in the shape that service hands out, on a host
  this deployment delivers to (``Settings.webpush_push_service_hosts``). The
  URL is stored and sent exactly as the browser handed it out; whose device
  it is is keyed on its one name (:func:`canonical_endpoint`), because two
  names of one device would otherwise be two owners of it;
- the connection goes only to public addresses, checked after resolution and
  pinned for the connection, with no redirect followed
  (``outbound_http.PublicOnlyTransport``, which every outbound caller shares).
  The allowlist alone would trust whatever the name resolves to at send time.

An entry is a host name matched exactly, or ``.suffix`` matching any host
under it (``.notify.windows.com`` for WNS, whose hosts are per region). An
entry must name hosts of a known push service: a host whose endpoints have
no grammar here has no key, so listing it could only make a device that
nobody may register. An IP literal is never an entry and never matches.

What this does not cover: who registers a subscription (only the person,
from the web app: ``services.push_subscriptions``) and whom it reaches (only
the identity that registered it: the database's ``push_endpoint_owners``).
"""

from __future__ import annotations

import ipaddress
import re
import string
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx


@dataclass(frozen=True)
class PushService:
    """A push service and the one shape of the endpoints it hands out.

    ``host`` is a host name, or ``.suffix`` for every host under it.
    ``key`` is the regular expression of an endpoint's key after
    ``https://<host>``, read the same way by Python's ``re`` and by
    PostgreSQL (it is part of the database CHECK). ``folds`` maps a path
    prefix the service also hands out onto the prefix the key is written
    with."""

    name: str
    host: str
    key: str
    folds: tuple[tuple[str, str], ...] = ()


# A token is one path segment in its canonical spelling (below): unreserved
# characters, and a percent-encoding only where the byte may not stand as
# itself. It may not be ``.`` or ``..`` (a dot segment, which the client
# removes), so it does not start with a dot. The sub-delimiters (``;``, ``=``,
# ``!`` and the rest) are refused as themselves: no service hands them out,
# and ``;`` and ``=`` are exactly what a router may read as a parameter or
# padding. ``{pct}`` is filled in with the percent-encodings below.
_B64URL_SEGMENT = r"[A-Za-z0-9_-]+"
_OPAQUE_SEGMENT = r"(?:[A-Za-z0-9_~-]|{pct})(?:[A-Za-z0-9._~-]|{pct})*"
_FCM_SEGMENT = r"(?:[A-Za-z0-9_~:-]|{pct})(?:[A-Za-z0-9._~:-]|{pct})*"

#: The push services of the browsers in use (2026-12), each with the shape of
#: its endpoints. A path or query outside that shape is refused, because the
#: service may route it to the same device under a second key: Mozilla's
#: router reads the token from the path alone and never the query, so
#: ``?x=y`` appended to a device's endpoint reached the same device (task
#: fcdd05c4, verification of 2026-12-08).
#:
#: - FCM (Chrome, Edge on Android, Opera, Brave, Samsung Internet):
#:   ``/fcm/send/<token>``, and ``/wp/<token>`` for newer subscriptions. The
#:   token is the FCM registration token, base64url with a ``:``. Whether FCM
#:   routes both prefixes to one registration is not measured; they are keyed
#:   as one, which cannot give a device two owners and costs nothing, since
#:   a token names one browser instance.
#: - Mozilla autopush (Firefox): ``/wpush/v1/<token>`` or ``/wpush/v2/<token>``,
#:   the token a Fernet token in base64url without padding. Measured on the
#:   service's source (autopush-rs, autoendpoint): the routes are
#:   ``/wpush/{api_version}/{token}`` and ``/wpush/{token}`` with the version
#:   defaulting to ``v1``, so ``/wpush/<t>`` is a second name of
#:   ``/wpush/v1/<t>`` and is refused; the token is re-padded with ``=``
#:   before decryption, so ``<t>==`` is a second name of ``<t>`` and ``=`` is
#:   refused; the query is never read.
#: - Apple (Safari on macOS and iOS): ``/<token>``, one segment.
#: - WNS (Edge on Windows, a host per region): ``/w/?token=<value>``, exactly
#:   that path and that one query name.
#:
#: Not covered: a service that changes the shape it hands out is refused until
#: its grammar here changes, which is the direction that fails closed.
PUSH_SERVICES: tuple[PushService, ...] = (
    PushService(
        "fcm",
        "fcm.googleapis.com",
        r"/fcm/send/" + _FCM_SEGMENT,
        folds=(("/wp/", "/fcm/send/"),),
    ),
    PushService(
        "mozilla",
        "updates.push.services.mozilla.com",
        r"/wpush/v[12]/" + _B64URL_SEGMENT,
    ),
    PushService("apple", "web.push.apple.com", r"/" + _OPAQUE_SEGMENT),
    # The query value is percent-encoded base64 as WNS hands it out; its
    # alphabet is the canonical query part's (below).
    PushService("wns", ".notify.windows.com", r"/w/\?token={query_part}"),
)

DEFAULT_PUSH_SERVICE_HOSTS: tuple[str, ...] = tuple(service.host for service in PUSH_SERVICES)

MAX_ENDPOINT_LENGTH = 2048


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]").split("%", 1)[0])
    except ValueError:
        return False
    return True


def normalise_hosts(entries: Iterable[str]) -> list[str]:
    """The allowlist as the matcher reads it, or ValueError for an entry that
    cannot name a push service: empty, an IP literal, a port, a path, a
    wildcard other than a leading dot."""
    out: list[str] = []
    for raw in entries:
        entry = raw.strip().lower()
        bare = entry[1:] if entry.startswith(".") else entry
        if (
            not bare
            or "." not in bare
            or _is_ip_literal(bare)
            or any(ch in bare for ch in "/:@*?#[]% \t")
            or bare.startswith(".")
            or bare.endswith(".")
        ):
            raise ValueError(f"not a push service host: {raw!r}")
        if not any(_entry_within(entry, service.host) for service in PUSH_SERVICES):
            raise ValueError(f"not a host of a known push service: {raw!r}")
        out.append(entry)
    return sorted(set(out))


def _entry_within(entry: str, service_host: str) -> bool:
    """Whether every host ``entry`` matches is a host of the service."""
    if not service_host.startswith("."):
        return entry == service_host
    bare = entry[1:] if entry.startswith(".") else entry
    return entry == service_host or bare.endswith(service_host)


def _host_allowed(host: str, hosts: Sequence[str]) -> bool:
    for entry in hosts:
        if entry.startswith("."):
            if host.endswith(entry) and len(host) > len(entry):
                return True
        elif host == entry:
            return True
    return False


class EndpointRefused(ValueError):
    """The endpoint is not a URL this server stores or delivers to; the
    message says why, for the log."""


# The characters a path segment keeps as they are: RFC 3986 ``pchar`` minus
# the percent sign. A query keeps only ``unreserved``. Everything else is
# percent-encoded, and a percent-encoding of a character the part keeps is
# decoded, so a part has one spelling for each sequence of bytes a server
# decodes from it.
_UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
_PATH_KEEPS = _UNRESERVED | frozenset("!$&'()*+,;=:@")
_HEX = frozenset(string.hexdigits)
_HOST = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+\Z")
_HTTPS_PORT = 443


def _canonical_part(text: str, keeps: frozenset[str]) -> str:
    out: list[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "%":
            pair = text[i + 1 : i + 3]
            if len(pair) != 2 or not set(pair) <= _HEX:
                raise EndpointRefused("malformed percent-encoding")
            decoded = chr(int(pair, 16))
            out.append(decoded if decoded in keeps else "%" + pair.upper())
            i += 3
            continue
        if ch not in keeps:
            raise EndpointRefused("character outside the URL alphabet")
        out.append(ch)
        i += 1
    return "".join(out)


def _canonical_path(path: str) -> str:
    if not path:
        return "/"
    segments = [_canonical_part(seg, _PATH_KEEPS) for seg in path.split("/")]
    # A dot segment is removed by the client before sending (httpx does), and
    # an empty segment is collapsed by many servers: either would give one
    # resource two spellings. A push service hands out neither.
    for i, seg in enumerate(segments[1:], start=1):
        if seg in (".", ".."):
            raise EndpointRefused("dot segment in the path")
        if seg == "" and i != len(segments) - 1:
            raise EndpointRefused("empty segment in the path")
    return "/".join(segments)


def _canonical_query(query: str) -> str:
    # One ``name=value`` pair, the shape WNS hands out (``/w/?token=...``).
    # More pairs would let order, repetition and empty pairs spell one
    # resource many ways, and no push service in use needs them.
    name, sep, value = query.partition("=")
    if not sep or not name or not value:
        raise EndpointRefused("query is not one name=value pair")
    return _canonical_part(name, _UNRESERVED) + "=" + _canonical_part(value, _UNRESERVED)


# The form :func:`canonical_endpoint` returns, one alternative per push
# service, as a POSIX-style regular
# expression both Python's ``re`` and PostgreSQL read the same way: the
# database refuses an ``endpoint_key`` that does not match it
# (``ck_push_subscriptions_endpoint_key_canonical``, migration 0064), so a
# row written by any path is keyed on the one spelling the owner compares. The
# percent-encodings listed are those of characters the part may not hold as
# themselves; any other encoding is a second spelling. Pinned against the
# function by ``core/tests/test_push_endpoint_canonical.py``.
_PATH_PCT = r"%(?:[01][0-9A-F]|2[0235F]|3[CEF]|5[B-E]|60|7[B-DF]|[89A-F][0-9A-F])"
_QUERY_PCT = r"%(?:[01][0-9A-F]|2[0-9A-CF]|3[A-F]|40|5[B-E]|60|7[B-DF]|[89A-F][0-9A-F])"
_QUERY_PART = r"(?:[A-Za-z0-9._~-]|" + _QUERY_PCT + r")+"
_HOST_LABELS = r"[a-z0-9-]+(?:\.[a-z0-9-]+)*"


def _service_key_pattern(service: PushService) -> str:
    host = re.escape(service.host.lstrip("."))
    if service.host.startswith("."):
        host = _HOST_LABELS + r"\." + host
    return host + service.key.format(pct=_PATH_PCT, query_part=_QUERY_PART)


CANONICAL_ENDPOINT_PATTERN = (
    r"^https://(?:" + "|".join(_service_key_pattern(svc) for svc in PUSH_SERVICES) + r")$"
)
_SERVICE_KEYS = {
    service.name: re.compile(r"https://" + _service_key_pattern(service))
    for service in PUSH_SERVICES
}
#: The database's CHECK on ``push_subscriptions.endpoint_key``, as SQL text
#: for SQLAlchemy, which reads ``:name`` in it as a bind parameter and renders
#: it as NULL in the DDL: ``(?:fcm`` became ``(?NULL``. Each colon is escaped
#: (``\:``), which SQLAlchemy renders as the colon itself.
CANONICAL_ENDPOINT_CHECK = (
    "endpoint_key ~ '" + CANONICAL_ENDPOINT_PATTERN.replace("'", "''").replace(":", "\\:") + "'"
)


def canonical_endpoint(endpoint: str) -> str:
    """The one name of a push endpoint, or :class:`EndpointRefused`.

    It is the key of whose a device is (``push_endpoint_owners``), never the
    URL sent: the send uses the endpoint as the browser handed it out, since
    a push service is free to compare its own URLs byte for byte. Two
    names of one push resource would be two owners of one device, so every
    URL that reaches the same resource has to come out as the same string
    here. Scheme and host are lowercased; the https port, written or empty,
    is dropped; an empty query or fragment is dropped, a fragment with
    content is refused; percent-encoding is decoded where the character may
    stand as itself and written with upper-case digits elsewhere; dot and
    empty path segments are refused. A host must be ASCII: nothing is
    IDNA-mapped, so a Unicode spelling of a listed host is refused rather
    than folded onto it.

    The host must be one of :data:`PUSH_SERVICES`, and what follows it must
    be the shape that service hands out; anything else is refused rather than
    keyed, because the service may route it to a device already keyed under
    its own name (a query appended to a Mozilla endpoint did). The result
    must read back unchanged through httpx, so the key names a request the
    client can make.

    The database holds every stored key to this form
    (``ck_push_subscriptions_endpoint_key_canonical``). Which hosts are push
    services, and whether the URL as written is safe to send, is
    :func:`endpoint_refusal`'s question, not this one's.
    """
    if len(endpoint) > MAX_ENDPOINT_LENGTH:
        raise EndpointRefused("too long")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F or ch == "\\" for ch in endpoint):
        raise EndpointRefused("control character, space or backslash")
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError as exc:
        raise EndpointRefused("not a URL") from exc
    if parts.scheme != "https":
        raise EndpointRefused("not https")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise EndpointRefused("credentials in the URL")
    if port not in (None, _HTTPS_PORT):
        raise EndpointRefused("not the https port")
    host = parts.hostname or ""
    if not _HOST.match(host):
        raise EndpointRefused("not a host name")
    if parts.fragment:
        raise EndpointRefused("fragment")
    service = _service_of(host)
    if service is None:
        raise EndpointRefused("not a push service")
    path = _canonical_path(parts.path)
    for handed_out, keyed in service.folds:
        if path.startswith(handed_out):
            path = keyed + path[len(handed_out) :]
    canonical = f"https://{host}{path}"
    if parts.query:
        canonical += "?" + _canonical_query(parts.query)
    if len(canonical) > MAX_ENDPOINT_LENGTH:
        raise EndpointRefused("too long")
    if not _SERVICE_KEYS[service.name].fullmatch(canonical):
        raise EndpointRefused(f"not an endpoint {service.name} hands out")
    try:
        sent = str(httpx.URL(canonical))
    except httpx.InvalidURL as exc:
        raise EndpointRefused("not a URL the client sends") from exc
    if sent != canonical:
        raise EndpointRefused("the client would send another URL")
    return canonical


def _service_of(host: str) -> PushService | None:
    for service in PUSH_SERVICES:
        if _host_allowed(host, (service.host,)):
            return service
    return None


def endpoint_refusal(endpoint: str, hosts: Sequence[str]) -> str | None:
    """``None`` when ``endpoint``, as written, may be sent to: a URL of an
    allowed push service; else why not. The reason is for the log; the person
    is told only that the subscription is not one this server delivers to.

    Asked of the URL that is stored and sent, not of its key: it must have a
    key (:func:`canonical_endpoint`), carry no fragment at all, and httpx,
    which sends it, must read the same scheme, host and port from it as the
    key was taken from, so what the check accepts is where the client
    connects."""
    if "#" in endpoint:
        return "fragment"
    try:
        canonical = canonical_endpoint(endpoint)
    except EndpointRefused as exc:
        return str(exc)
    host = urlsplit(canonical).hostname or ""
    if _is_ip_literal(host) or not _host_allowed(host, hosts):
        return "not a push service host"
    try:
        sent = httpx.URL(endpoint)
    except httpx.InvalidURL:
        return "not a URL the client sends"
    if sent.scheme != "https" or sent.host != host or sent.port not in (None, _HTTPS_PORT):
        return "the client would connect elsewhere"
    return None


__all__ = [
    "CANONICAL_ENDPOINT_CHECK",
    "CANONICAL_ENDPOINT_PATTERN",
    "DEFAULT_PUSH_SERVICE_HOSTS",
    "MAX_ENDPOINT_LENGTH",
    "PUSH_SERVICES",
    "EndpointRefused",
    "PushService",
    "canonical_endpoint",
    "endpoint_refusal",
    "normalise_hosts",
]
