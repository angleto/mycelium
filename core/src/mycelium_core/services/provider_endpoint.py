"""Which key goes to which address: the one place that pairs them.

A workspace may point its model provider at an address of its own, for a
gateway or a compatible server, and pays there with its own key. The
platform's key goes only to the address the operator configured. The two used
to be chosen apart, in four places, each with "the workspace's address, or
ours" beside "the workspace's key, or ours": a workspace with an address and
no key was sent the platform's key at that address (found on 23 December 2026,
reviewing task e33caea7).

Not covered: where a workspace's own address points. It is not checked here to
be a public one.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode


@dataclass(frozen=True, slots=True)
class Endpoint:
    key: str = field(repr=False)
    base_url: str


def endpoint(
    *, own_key: str | None, own_address: str | None, platform_key: str, platform_address: str
) -> Endpoint:
    """The workspace's key at the workspace's address, or the platform's at
    the platform's. The workspace's key falls back to the platform's address,
    which is the provider's; the platform's key never leaves it, whatever is
    stored."""
    if own_key:
        return Endpoint(key=own_key, base_url=own_address or platform_address)
    return Endpoint(key=platform_key, base_url=platform_address)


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
