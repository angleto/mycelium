"""Which key goes to which address: the one place that pairs them.

A workspace may point its model provider at an address of its own, for a
gateway or a compatible server, and pays there with its own key. The
platform's key goes only to the address the operator configured. The two used
to be chosen apart, in four places, each with "the workspace's address, or
ours" beside "the workspace's key, or ours": a workspace with an address and
no key was sent the platform's key at that address (found on 23 December 2026,
reviewing task e33caea7).

A workspace's own address is on the public internet: whoever administers a
workspace would otherwise point the server at a machine of the network it runs
in, and read the answer. It is judged when it is saved
(:func:`require_public_address`), so the person is told, and again at every
connection (``ai_providers.Endpoint``), because a name can answer differently
later. The operator's address is not judged: it may be an internal gateway.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from mycelium_core.ai_providers import Endpoint, is_base
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.outbound_http import OutboundRefused, resolve_public


def endpoint(
    *, own_key: str | None, own_address: str | None, platform_key: str, platform_address: str
) -> Endpoint:
    """The workspace's key at the workspace's address, or the platform's at
    the platform's. The workspace's key falls back to the platform's address,
    which is the provider's; the platform's key never leaves it, whatever is
    stored."""
    if own_key and own_address:
        return Endpoint(key=own_key, base_url=own_address, public_only=True)
    return Endpoint(key=own_key or platform_key, base_url=platform_address, public_only=False)


async def require_public_address(address: str | None) -> None:
    """Refuse an address of the workspace's own that a connection would refuse:
    not https, not on the public internet, or no base for the path of a call.
    The last is refused without repeating it, because a query may hold a key."""
    if not address:
        return
    if not is_base(address):
        raise DomainError(MessageCode.PROVIDER_ADDRESS_NOT_A_BASE)
    refused = DomainError(MessageCode.PROVIDER_ADDRESS_NOT_PUBLIC, address=address)
    try:
        url = urlsplit(address)
        host, port = url.hostname, url.port or 443
    except ValueError as exc:  # a bracket left open, a port that is no number
        raise refused from exc
    if url.scheme != "https" or not host:
        raise refused
    try:
        await resolve_public(host, port)
    except OutboundRefused as exc:
        raise refused from exc


def require_key_with_address(
    *,
    address: str | None,
    api_key: str | None,
    stored_address: str | None,
    has_stored_key: bool,
) -> None:
    """Refuse an address of the workspace's own that does not come with its
    key: with no key it would be ignored without a word, and a key stored
    earlier, which nobody can read back, would be sent where whoever changes
    the address likes. An address left as it was keeps the key it has.
    ``api_key`` as the setters take it: None leaves the stored one, an empty
    string clears it."""
    if not address or api_key:
        return
    if api_key is None and has_stored_key and address == stored_address:
        return
    raise DomainError(MessageCode.PROVIDER_ADDRESS_NEEDS_KEY)
