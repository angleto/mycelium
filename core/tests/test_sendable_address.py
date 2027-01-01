"""Which addresses a request can be made of (``outbound_http.sendable``, task
d5fb8bda), and that the transport holds the rule on its own.

What the routes answer is in ``api/tests/test_malformed_address.py``, the rows
already stored in ``test_mcp_connections_service.py``, the links of a pull
sync in ``test_source_sync.py``.

Observed on d87ee7608, where ``sendable`` did not exist: the transport looked
up the name of ``:99999``, ``:-1`` and ``:0`` and handed each on, which ended
in an ``ExceptionGroup`` for the first two; a stored webhook address failed
with the codec's own words.
"""

from __future__ import annotations

import httpx
import pytest

from mycelium_core import outbound_http
from mycelium_core.errors import UnprocessableError
from mycelium_core.outbound_http import OutboundRefused, PublicOnlyTransport
from mycelium_core.services import webhooks

# Stands for what a presigned URL or a user's password would carry.
_SECRET = "s3cr3t-signature"

_PORTS = ["99999", "65536", "-1", "0", "abc", "+80", "8_0", "%38", "\u0664\u0664\u0663"]
_REFUSED = [
    *(f"https://a.example:{port}/x" for port in _PORTS),
    "https://[::g]/x",
    "https://[::1/x",
    "https://::1]/x",
    "https://[]/x",
    "https://[v1.a]/x",
    "https://xn--a.example/x",
    "https://xn--.example/x",
    "https://xn--99999999.example/x",
    "https://xn--ls8h.example/x",
    "https://[fe80::1%\u00e9]/x",
    "https:///x",
    "https://:80/x",
    "https://user@/x",
    "https:x",
    "/x",
    "",
    " https://a.example/",
]


@pytest.mark.parametrize("address", _REFUSED)
def test_no_request_can_be_made_of_it(address: str) -> None:
    with pytest.raises(OutboundRefused):
        outbound_http.sendable(address)


@pytest.mark.parametrize(
    ("address", "host", "port"),
    [
        ("https://a.example/x", "a.example", None),
        ("https://a.example:/x", "a.example", None),
        ("https://a.example:443/x", "a.example", None),
        ("https://a.example:1/x", "a.example", 1),
        ("https://a.example:65535/x", "a.example", 65535),
        ("https://[2606:4700::1]:8443/x", "2606:4700::1", 8443),
        ("https://b\u00fccher.example/x", "b\u00fccher.example", None),
    ],
)
def test_it_is_read_as_the_client_reads_it(address: str, host: str, port: int | None) -> None:
    url = outbound_http.sendable(address)
    assert (url.host, url.port) == (host, port)


@pytest.mark.parametrize("address", ["https://a.example:+80/x", "https://a.example:\u0664/x"])
def test_httpx_alone_would_read_another_port(address: str) -> None:
    """Why ``sendable`` asks ``urlsplit`` too: httpx turns what nobody wrote as
    a port into one. If this fails, httpx grew strict and that line can go."""
    assert httpx.URL(address).port in (80, 4)
    with pytest.raises(OutboundRefused):
        outbound_http.sendable(address)


@pytest.mark.parametrize(
    "address",
    [
        f"https://user:{_SECRET}@xn--{_SECRET}.example/x?sig={_SECRET}",
        f"https://user:{_SECRET}@[::g]/x?sig={_SECRET}",
        f"https://a.example:{_SECRET}/x",
        f"https://user:{_SECRET}@a.example:99999/x?sig={_SECRET}",
        f"https://user:{_SECRET}@a.example:0/x?sig={_SECRET}",
        f"https:///{_SECRET}",
    ],
)
def test_the_reason_repeats_nothing_of_the_address(address: str) -> None:
    with pytest.raises(OutboundRefused) as refused:
        outbound_http.sendable(address)
    exc = refused.value
    assert _SECRET not in exc.reason and "example" not in exc.reason
    # Not through the chain either, which a traceback in the log prints.
    assert exc.__cause__ is None
    assert exc.__context__ is None or exc.__suppress_context__


@pytest.mark.parametrize("port", [99999, 65536, -1, 0])
async def test_the_transport_refuses_the_port_of_a_caller_that_did_not_ask(port: int) -> None:
    """The model providers, the web push and the MCP SDK's session send through
    the transport without ``sendable``."""
    asked: list[object] = []

    async def resolve(host: str, port: int) -> list[str]:
        asked.append((host, port))
        return ["93.184.215.14"]

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200)

    transport = PublicOnlyTransport(httpx.MockTransport(answer), resolve=resolve)
    async with httpx.AsyncClient(transport=transport) as http:
        with pytest.raises(OutboundRefused, match="port"):
            await http.get(f"https://a.example:{port}/x")
    assert asked == []


async def test_a_webhook_is_judged_by_the_name_a_send_looks_up() -> None:
    """``xn--strae-oqa`` decodes to a name the resolver's codec writes another
    way: the check and the send must still ask about the same one."""
    asked: list[tuple[str, int]] = []

    async def resolve(host: str, port: int) -> list[str]:
        asked.append((host, port))
        return ["93.184.215.14"]

    sender = webhooks.DefaultSender(
        inner=httpx.MockTransport(lambda _request: httpx.Response(204)), resolve=resolve
    )
    for address in (
        "https://xn--strae-oqa.example/h",
        "https://B\u00fccher.example:8443/h",
        "https://a.example:/h",
    ):
        asked.clear()
        await webhooks.assert_safe_destination(address, resolve=resolve)
        sent = await sender.send(url=address, headers={}, body=b"{}", timeout_s=5)
        assert sent.ok, sent.error
        assert len(asked) == 2 and asked[0] == asked[1], address


@pytest.mark.parametrize(
    "address", ["https://xn--ls8h.example/h", "https://a.example:99999/h", "https://[::g]/h"]
)
async def test_a_stored_webhook_says_the_destination_was_refused(address: str) -> None:
    async def resolve(host: str, port: int) -> list[str]:
        return ["93.184.215.14"]

    with pytest.raises(UnprocessableError):
        await webhooks.assert_safe_destination(address, resolve=resolve)
    sent = await webhooks.DefaultSender(resolve=resolve).send(
        url=address, headers={}, body=b"{}", timeout_s=5
    )
    assert (sent.ok, sent.error) == (False, "unsafe destination: not a public https address")
