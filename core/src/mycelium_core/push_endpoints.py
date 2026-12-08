"""Which URLs a browser push subscription may name: a push service, nothing else.

A Web Push subscription (RFC 8030) is a URL the browser's push service hands
the browser, and the server POSTs every notification of the person to it. The
URL arrives in a request body, so without a rule it is a URL the caller
chose: it was, and a token presenting ``http://169.254.169.254/...`` had the
worker send each of the person's notifications to the cloud metadata address
(task fcdd05c4). Two rules close it, and this module is the first:

- the endpoint is an ``https`` URL on the default port, with no credentials in
  it, on a host of a push service this deployment delivers to
  (``Settings.webpush_push_service_hosts``). The browsers in use hand out
  endpoints on four services, named in :data:`DEFAULT_PUSH_SERVICE_HOSTS`.
  The URL is stored and sent exactly as the browser handed it out; whose
  device it is is keyed on its one spelling (:func:`canonical_endpoint`),
  because two spellings of one device would otherwise be two owners of it;
- the connection goes only to public addresses, checked after resolution and
  pinned for the connection, with no redirect followed
  (``outbound_http.PublicOnlyTransport``, which every outbound caller shares).
  The allowlist alone would trust whatever the name resolves to at send time.

An entry is a host name matched exactly, or ``.suffix`` matching any host
under it (``.notify.windows.com`` for WNS, whose hosts are per region). An IP
literal is never an entry and never matches, so no configuration turns the
allowlist into an address list.

What this does not cover: who registers a subscription (only the person,
from the web app: ``services.push_subscriptions``) and whom it reaches (only
the identity that registered it: the database's ``push_endpoint_owners``).
"""

from __future__ import annotations

import ipaddress
import re
import string
from collections.abc import Iterable, Sequence
from urllib.parse import urlsplit

import httpx

#: The push services of the browsers in use (2026-12): Chrome, Edge-on-Android,
#: Opera, Brave, Samsung Internet (FCM); Firefox (Mozilla autopush); Safari
#: on macOS and iOS (Apple); Edge on Windows (WNS, a host per region).
DEFAULT_PUSH_SERVICE_HOSTS: tuple[str, ...] = (
    "fcm.googleapis.com",
    "updates.push.services.mozilla.com",
    "web.push.apple.com",
    ".notify.windows.com",
)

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
        out.append(entry)
    return sorted(set(out))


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


# The form :func:`canonical_endpoint` returns, as a POSIX-style regular
# expression both Python's ``re`` and PostgreSQL read the same way: the
# database refuses an ``endpoint_key`` that does not match it
# (``ck_push_subscriptions_endpoint_key_canonical``, migration 0064), so a
# row written by any path is keyed on the one spelling the owner compares. The
# percent-encodings listed are those of characters the part may not hold as
# themselves; any other encoding is a second spelling. Pinned against the
# function by ``core/tests/test_push_endpoint_canonical.py``.
_PATH_PCT = r"%(?:[01][0-9A-F]|2[0235F]|3[CEF]|5[B-E]|60|7[B-DF]|[89A-F][0-9A-F])"
_QUERY_PCT = r"%(?:[01][0-9A-F]|2[0-9A-CF]|3[A-F]|40|5[B-E]|60|7[B-DF]|[89A-F][0-9A-F])"
_SEGMENT = r"(?:[A-Za-z0-9._~!$&'()*+,;=:@-]|" + _PATH_PCT + r")+"
_QUERY_PART = r"(?:[A-Za-z0-9._~-]|" + _QUERY_PCT + r")+"
CANONICAL_ENDPOINT_PATTERN = (
    r"^https://[a-z0-9-]+(?:\.[a-z0-9-]+)+"
    r"(?:/|(?:/(?!\.\.?(?:/|\?|$))" + _SEGMENT + r")+/?)"
    r"(?:\?" + _QUERY_PART + "=" + _QUERY_PART + r")?$"
)
#: The database's CHECK on ``push_subscriptions.endpoint_key``, as SQL.
CANONICAL_ENDPOINT_CHECK = "endpoint_key ~ '" + CANONICAL_ENDPOINT_PATTERN.replace("'", "''") + "'"


def canonical_endpoint(endpoint: str) -> str:
    """The one spelling of a push endpoint, or :class:`EndpointRefused`.

    It is the key of whose a device is (``push_endpoint_owners``), never the
    URL sent: the send uses the endpoint as the browser handed it out, since
    a push service is free to compare its own URLs byte for byte. Two
    spellings of one push resource would be two owners of one device, so
    every spelling the client sends to the same resource has to come out as
    the same string here. Scheme and host are lowercased; the https port, written
    or empty, is dropped; an empty query or fragment is dropped, a fragment
    with content is refused; percent-encoding is decoded where the character
    may stand as itself and written with upper-case digits elsewhere; dot and
    empty path segments are refused. A host must be ASCII: nothing is
    IDNA-mapped, so a Unicode spelling of a listed host is refused rather
    than folded onto it. The result must read back unchanged through httpx,
    so the key names a request the client can make.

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
    canonical = f"https://{host}{_canonical_path(parts.path)}"
    if parts.query:
        canonical += "?" + _canonical_query(parts.query)
    if len(canonical) > MAX_ENDPOINT_LENGTH:
        raise EndpointRefused("too long")
    try:
        sent = str(httpx.URL(canonical))
    except httpx.InvalidURL as exc:
        raise EndpointRefused("not a URL the client sends") from exc
    if sent != canonical:
        raise EndpointRefused("the client would send another URL")
    return canonical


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
    "EndpointRefused",
    "canonical_endpoint",
    "endpoint_refusal",
    "normalise_hosts",
]
