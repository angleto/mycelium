"""A host the DNS cannot hold, wherever a connection takes a name (task b45f8974).

What the four routes that save an address answer is in
``api/tests/test_malformed_host.py``, the mail connections are in
``test_mail_transport.py``.

Observed on d3182cdf: ``UnicodeError`` out of ``resolve_public`` and out of a
discovery, for every host here but the name over 253 characters; a webhook
already stored failed with the codec's own words.
"""

from __future__ import annotations

import httpx
import pytest

from mycelium_core.errors import UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.outbound_http import (
    OutboundRefused,
    PublicOnlyTransport,
    resolve_public,
    system_resolve,
)
from mycelium_core.services import mcp_connections, webhooks

_EMPTY_LABEL = "api..example"
_LONG_LABEL = f"{'a' * 70}.example"
_LONG_NAME = ".".join(["a" * 60] * 5)


@pytest.mark.parametrize(
    "host", [_EMPTY_LABEL, ".example", _LONG_LABEL, _LONG_NAME, "b\u00fc..example"]
)
async def test_it_is_refused_as_a_name_that_does_not_resolve(host: str) -> None:
    with pytest.raises(OutboundRefused, match="cannot resolve"):
        await resolve_public(host, 443)


@pytest.mark.parametrize("host", [_EMPTY_LABEL, _LONG_LABEL])
async def test_a_stored_webhook_says_the_destination_was_refused(host: str) -> None:
    sent = await webhooks.DefaultSender().send(
        url=f"https://{host}/in", headers={}, body=b"{}", timeout_s=5
    )
    assert (sent.ok, sent.error) == (False, "unsafe destination: not a public https address")


@pytest.mark.parametrize("host", [_EMPTY_LABEL, _LONG_LABEL])
async def test_a_servers_own_metadata_may_name_one(host: str) -> None:
    """The second address of a discovery is the remote server's word."""

    async def resolve(name: str, port: int) -> list[str]:
        return ["8.8.8.8"] if name == "mcp.example" else await system_resolve(name, port)

    def answer(_request: httpx.Request) -> httpx.Response:
        where = f'Bearer resource_metadata="https://{host}/metadata"'
        return httpx.Response(401, headers={"www-authenticate": where})

    transport = PublicOnlyTransport(httpx.MockTransport(answer), resolve=resolve)
    async with httpx.AsyncClient(transport=transport) as http:
        with pytest.raises(UnprocessableError) as refused:
            await mcp_connections.discover(http, "https://mcp.example/mcp")
    assert refused.value.code is MessageCode.MCP_SERVER_UNREACHABLE
