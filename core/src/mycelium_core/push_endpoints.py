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
  endpoints on four services, named in :data:`DEFAULT_PUSH_SERVICE_HOSTS`;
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
from collections.abc import Iterable, Sequence
from urllib.parse import urlsplit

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


def endpoint_refusal(endpoint: str, hosts: Sequence[str]) -> str | None:
    """``None`` when ``endpoint`` is a URL of an allowed push service, else
    why not. The reason is for the log; the person is told only that the
    subscription is not one this server delivers to."""
    if len(endpoint) > MAX_ENDPOINT_LENGTH:
        return "too long"
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F or ch == "\\" for ch in endpoint):
        return "control character, space or backslash"
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        return "not a URL"
    if parts.scheme != "https":
        return "not https"
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return "credentials in the URL"
    if port not in (None, 443):
        return "not the https port"
    host = (parts.hostname or "").lower()
    if not host:
        return "no host"
    if host.endswith(".") or _is_ip_literal(host):
        return "not a push service host"
    if parts.fragment:
        return "fragment"
    if not _host_allowed(host, hosts):
        return "not a push service host"
    return None


__all__ = [
    "DEFAULT_PUSH_SERVICE_HOSTS",
    "MAX_ENDPOINT_LENGTH",
    "endpoint_refusal",
    "normalise_hosts",
]
