"""Outbound connections to an address a person chose: only to the public internet.

Four callers send requests to URLs that someone outside the server's code
picked: the client metadata documents of OAuth clients (``oauth.cimd``,
unauthenticated callers), the remote MCP servers a person connects
(``services.mcp_connections``), the outbound webhooks (``services.webhooks``)
and the browser push endpoints a person's device registered
(``services.notifications_webpush``). All need the same answer to one
question, "does a connection to this address reach the public internet":
:func:`is_global_address` is the one implementation of it, and
:func:`resolve_public` the one place a name becomes addresses to judge.

:class:`PublicOnlyTransport` applies it to EVERY request a client sends, not
only to the URL a person typed: an MCP server's metadata names further URLs
(its authorization server, token, registration and revocation endpoints), and
each of them is a URL the server would otherwise fetch on the remote's word.
For each request it

- refuses anything but ``https``;
- resolves the name once, on a thread pool of its own, and refuses the request
  if ANY address is not global (which address a connection would pick is not
  ours to predict);
- connects to the address it checked, carrying the name as ``Host`` and as TLS
  SNI, so the certificate is still verified against the name and there is no
  second lookup for DNS rebinding to answer differently.

The IMAP and SMTP connections of a person's mail account ask
:func:`resolve_public` too and pin the address to their own socket
(``mail_transport``). They alone may pass ``allow_loopback``, on a deploy that
declares itself local (``Settings.local_deploy``).

Redirects are the client's business; the clients built here never follow
them (a redirect is a second, unchecked URL). The environment's proxy settings
are ignored for the same reason.

What this does NOT protect against: a public host is reachable by design, so a
person can make the server talk to any public service, as they could from
their own browser; the request is bounded in time and size by the caller. A
caller that must reach only some public hosts (web push reaches only the
browsers' push services) says which on top of this.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor

import httpx

Resolve = Callable[[str, int], Awaitable[list[str]]]


class OutboundRefused(httpx.TransportError):
    """The request was not sent: its destination is not on the public
    internet, or not https. A transport error, so a caller that already
    handles "the remote could not be reached" handles this the same way;
    ``reason`` is for the log, never for the person (it may name an address).
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
# SIIT IPv4-translated addresses (RFC 2765/6145), which ``ipv4_mapped`` does
# not recognise, and the deprecated site-local range, which ``is_global``
# does not exclude. Both refused outright.
_SIIT_TRANSLATED = ipaddress.IPv6Network("::ffff:0:0:0/96")
_SITE_LOCAL = ipaddress.IPv6Network("fec0::/10")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")
_IPV4_COMPATIBLE = ipaddress.IPv6Network("::/96")


def is_global_address(address: str) -> bool:
    """Whether a connection to ``address`` reaches the public internet.

    An IPv6 address that CARRIES an IPv4 address is judged by the IPv4 it
    carries, because that is where a translator or tunnel delivers it:
    IPv4-mapped (``::ffff:a.b.c.d``), IPv4-compatible (``::a.b.c.d``), NAT64
    (``64:ff9b::/96``) and 6to4 (``2002::/16``). Local-use NAT64
    (``64:ff9b:1::/48``), SIIT (``::ffff:0:0:0/96``), site-local
    (``fec0::/10``) and Teredo are refused outright: what they reach depends
    on a translator or a site this process cannot see."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if (
            ip in _NAT64_LOCAL
            or ip in _SIIT_TRANSLATED
            or ip in _SITE_LOCAL
            or ip.teredo is not None
        ):
            return False
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64_WELL_KNOWN or (ip in _IPV4_COMPATIBLE and int(ip) > 1):
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip.sixtofour is not None:
            ip = ip.sixtofour
    return ip.is_global and not ip.is_multicast


def _is_loopback(address: str) -> bool:
    """Whether ``address`` is this machine: ``127.0.0.0/8``, ``::1`` and the
    IPv4-mapped spelling of the first. Another range that carries an IPv4
    loopback (NAT64, 6to4) delivers it to a translator, not here."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    mapped = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) else None
    return (mapped or ip).is_loopback


# getaddrinfo blocks a thread and cannot be cancelled. A small pool of its own,
# so a resolver that never answers occupies these threads and never the
# default executor the rest of the process shares. Four, because the callers
# are people connecting a source, a handful at a time; past that, lookups queue
# here and the caller's own deadline ends the wait.
_DNS_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="outbound-dns")


async def system_resolve(host: str, port: int) -> list[str]:
    """Every address the system resolver gives for ``host``."""
    infos = await asyncio.wrap_future(
        _DNS_POOL.submit(socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM)
    )
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


async def resolve_public(
    host: str,
    port: int,
    *,
    resolve: Resolve = system_resolve,
    allow_loopback: bool = False,
) -> list[str]:
    """The addresses ``host`` resolves to, or :class:`OutboundRefused` unless
    EVERY one of them is public.

    The one place a name becomes addresses for a connection to a URL a person
    chose: the transport below, the webhook check at create time and the
    client metadata fetch all ask here, so no two of them can disagree about
    what "public" means. An IP literal is classified as written, with no
    lookup. A name the system resolver accepts as a number (``2852039166``,
    ``0251.0376.0251.0376``) is not a literal to :mod:`ipaddress` and is
    resolved, which turns it into the address it spells and is then judged
    by that address.

    ``allow_loopback`` admits this machine as well and nothing else: a private
    or link-local address stays refused."""
    if not host:
        raise OutboundRefused("no host")
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        addresses = [host]
    except ValueError:
        try:
            addresses = await resolve(host, port)
        except (OSError, UnicodeError) as exc:
            # UnicodeError: the resolver encodes a name before it asks, and no
            # encoding holds a label that is empty or longer than 63 characters.
            raise OutboundRefused(f"cannot resolve {host}: {exc}") from exc
    if not addresses:
        raise OutboundRefused(f"{host} has no address")
    if not all(is_global_address(a) or (allow_loopback and _is_loopback(a)) for a in addresses):
        raise OutboundRefused(f"{host} resolves to a non-public address among {addresses}")
    return addresses


class PublicOnlyTransport(httpx.AsyncBaseTransport):
    """Wraps a transport so every request goes to a checked public address.

    ``inner`` and ``resolve`` are the seams: production passes httpx's own
    transport and :func:`system_resolve`; a test passes a fake server and a
    fake resolver, and the check in between is the real one."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport | None = None,
        *,
        resolve: Resolve = system_resolve,
    ) -> None:
        self._inner = inner or httpx.AsyncHTTPTransport(trust_env=False)
        self._resolve = resolve

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.scheme != "https":
            raise OutboundRefused(f"scheme {url.scheme!r} is not https")
        host = url.host
        addresses = await resolve_public(host, url.port or 443, resolve=self._resolve)
        # Connect to the address just checked. ``Host`` was set from the URL
        # when the request was built and stays the name; SNI carries the name
        # so the certificate is verified against it, not against the address.
        request.url = url.copy_with(host=addresses[0].split("%", 1)[0])
        request.extensions = {**request.extensions, "sni_hostname": host}
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


async def read_capped(response: httpx.Response, limit: int) -> bytes:
    """The body of a streamed response as received, or refuse past ``limit``
    bytes. Raw bytes, never decoded: a compressed body would be inflated
    before it is counted (callers send ``Accept-Encoding: identity``)."""
    buf = bytearray()
    async for chunk in response.aiter_raw():
        buf.extend(chunk)
        if len(buf) > limit:
            raise OutboundRefused(f"response larger than {limit} bytes")
    return bytes(buf)


__all__ = [
    "OutboundRefused",
    "PublicOnlyTransport",
    "Resolve",
    "is_global_address",
    "read_capped",
    "resolve_public",
    "system_resolve",
]
