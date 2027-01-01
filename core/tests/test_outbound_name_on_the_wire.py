"""The name a request leaves under: looked up, sent as TLS SNI, checked in the
certificate and written in ``Host`` is one name, the ASCII one of the URL
(task dad68d3e).

Observed failing on 994e3f4e6, where the transport looked up the decoded name
and Python's codec (IDNA 2003) wrote it back another way:

- a request to ``xn--strae-oqa.example`` was accepted by a server holding a
  certificate for ``strasse.example``, and one to ``xn--3xa.example`` by the
  holder of ``xn--4xa.example``, with ``Host`` still naming the first;
- the server that did hold the certificate of the name asked for was refused.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from mycelium_core.outbound_http import PublicOnlyTransport
from mycelium_core.services import webhooks

_PUBLIC = "93.184.215.14"


@dataclass
class _Resolver:
    """Answers every name with one public address and records what it was asked."""

    asked: list[tuple[str, int]] = field(default_factory=list)

    async def __call__(self, host: str, port: int) -> list[str]:
        self.asked.append((host, port))
        return [_PUBLIC]


# Address, name on the wire, name the IDNA 2003 codec makes of the decoded one.
_DEVIATING = [
    pytest.param("https://xn--strae-oqa.example/h", "xn--strae-oqa.example", "strasse.example"),
    pytest.param("https://stra\u00dfe.example/h", "xn--strae-oqa.example", "strasse.example"),
    pytest.param("https://xn--3xa.example/h", "xn--3xa.example", "xn--4xa.example"),
    pytest.param("https://\u03c2.example/h", "xn--3xa.example", "xn--4xa.example"),
    # A zero-width joiner, which the codec drops.
    pytest.param(
        "https://xn--11b2ezcw70k.example/h", "xn--11b2ezcw70k.example", "xn--11b2ezc.example"
    ),
]


@pytest.mark.parametrize(("address", "name", "other"), _DEVIATING)
def test_the_codec_still_writes_another_name(address: str, name: str, other: str) -> None:
    """The premise of the cases below: if this fails, they no longer tell the
    decoded name from the one on the wire."""
    url = httpx.URL(address)
    assert url.raw_host == name.encode()
    assert url.host.encode("idna") == other.encode()


@pytest.mark.parametrize(
    ("address", "name", "host_header"),
    [
        ("https://xn--strae-oqa.example/h", "xn--strae-oqa.example", "xn--strae-oqa.example"),
        ("https://XN--STRAE-OQA.example/h", "xn--strae-oqa.example", "xn--strae-oqa.example"),
        ("https://stra\u00dfe.example/h", "xn--strae-oqa.example", "xn--strae-oqa.example"),
        ("https://xn--3xa.example/h", "xn--3xa.example", "xn--3xa.example"),
        ("https://\u03c2.example/h", "xn--3xa.example", "xn--3xa.example"),
        (
            "https://B\u00fccher.example:8443/h",
            "xn--bcher-kva.example",
            "xn--bcher-kva.example:8443",
        ),
        ("https://example.com/h", "example.com", "example.com"),
        ("https://EXAMPLE.COM/h", "example.com", "example.com"),
    ],
)
async def test_lookup_sni_and_host_are_one_name(address: str, name: str, host_header: str) -> None:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(204)

    resolver = _Resolver()
    transport = PublicOnlyTransport(httpx.MockTransport(answer), resolve=resolver)
    async with httpx.AsyncClient(transport=transport) as http:
        await http.get(address)
    assert resolver.asked == [(name, httpx.URL(address).port or 443)]
    (request,) = sent
    assert request.extensions["sni_hostname"] == name
    assert request.headers["host"] == host_header
    assert request.url.host == _PUBLIC


@pytest.mark.parametrize(
    ("address", "literal", "host_header"),
    [
        ("https://1.1.1.1/h", "1.1.1.1", "1.1.1.1"),
        # ``raw_host`` carries no brackets, which ``Host`` needs.
        ("https://[2606:4700:4700::1111]/h", "2606:4700:4700::1111", "[2606:4700:4700::1111]"),
    ],
)
async def test_a_literal_is_not_looked_up(address: str, literal: str, host_header: str) -> None:
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(204)

    resolver = _Resolver()
    transport = PublicOnlyTransport(httpx.MockTransport(answer), resolve=resolver)
    async with httpx.AsyncClient(transport=transport) as http:
        await http.get(address)
    assert resolver.asked == []
    (request,) = sent
    assert request.extensions["sni_hostname"] == literal
    assert request.headers["host"] == host_header
    assert request.url.host == literal


@pytest.mark.parametrize(("address", "name", "other"), _DEVIATING)
async def test_a_webhook_is_judged_by_the_name_on_the_wire(
    address: str, name: str, other: str
) -> None:
    resolver = _Resolver()
    await webhooks.assert_safe_destination(address, resolve=resolver)
    assert resolver.asked == [(name, 443)]


# --- over real TLS -----------------------------------------------------------


@dataclass(frozen=True)
class _Issued:
    cert: x509.Certificate
    key: ec.EllipticCurvePrivateKey


def _issue(subject: str, *, by: _Issued | None = None) -> _Issued:
    """An authority, or with ``by`` a server's certificate for ``subject``."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)])
    now = dt.datetime.now(tz=dt.UTC)
    try:
        san: x509.GeneralName = x509.IPAddress(ipaddress.ip_address(subject))
    except ValueError:
        san = x509.DNSName(subject)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(by.cert.subject if by else name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([san]), critical=False)
        .add_extension(x509.BasicConstraints(ca=by is None, path_length=None), critical=True)
        .sign(by.key if by else key, hashes.SHA256())
    )
    return _Issued(cert, key)


@dataclass
class _Server:
    port: int = 0
    sni: list[str | None] = field(default_factory=list)
    hosts: list[str] = field(default_factory=list)


@asynccontextmanager
async def _serving(holder: str, authority: _Issued, tmp_path: Path) -> AsyncIterator[_Server]:
    """An HTTPS server on this machine whose certificate names ``holder``."""
    issued = _issue(holder, by=authority)
    pem = tmp_path / "server.pem"
    pem.write_bytes(
        issued.cert.public_bytes(serialization.Encoding.PEM)
        + issued.key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    seen = _Server()

    def sni(_socket: ssl.SSLObject, name: str | None, _context: ssl.SSLContext) -> None:
        seen.sni.append(name)

    context.sni_callback = sni

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("ascii")
        seen.hosts += [
            line.split(":", 1)[1].strip()
            for line in head.split("\r\n")
            if line.lower().startswith("host:")
        ]
        writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=context)
    seen.port = server.sockets[0].getsockname()[1]
    try:
        yield seen
    finally:
        server.close()
        await server.wait_closed()


class _ToThisMachine(httpx.AsyncBaseTransport):
    """httpx's own transport, its socket opened to the server above instead of
    the public address. The name for TLS and ``Host`` pass through untouched."""

    def __init__(self, port: int, authority: _Issued) -> None:
        pem = authority.cert.public_bytes(serialization.Encoding.PEM).decode()
        self._inner = httpx.AsyncHTTPTransport(
            verify=ssl.create_default_context(cadata=pem), trust_env=False
        )
        self._port = port

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request.url = request.url.copy_with(host="127.0.0.1", port=self._port)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


async def _get(address: str, server: _Server, authority: _Issued) -> httpx.Response:
    transport = PublicOnlyTransport(_ToThisMachine(server.port, authority), resolve=_Resolver())
    async with httpx.AsyncClient(transport=transport) as http:
        return await http.get(address)


@pytest.mark.parametrize(("address", "name", "other"), _DEVIATING)
async def test_the_holder_of_the_name_receives_the_request(
    address: str, name: str, other: str, tmp_path: Path
) -> None:
    authority = _issue("an authority")
    async with _serving(name, authority, tmp_path) as server:
        response = await _get(address, server, authority)
    assert response.status_code == 204
    assert (server.sni, server.hosts) == ([name], [name])


@pytest.mark.parametrize(("address", "name", "other"), _DEVIATING)
async def test_the_holder_of_the_other_name_receives_nothing(
    address: str, name: str, other: str, tmp_path: Path
) -> None:
    authority = _issue("an authority")
    async with _serving(other, authority, tmp_path) as server:
        with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
            await _get(address, server, authority)
    assert server.hosts == []


@pytest.mark.parametrize(
    ("address", "literal"),
    [
        ("https://1.1.1.1/h", "1.1.1.1"),
        ("https://[2606:4700:4700::1111]/h", "2606:4700:4700::1111"),
    ],
)
async def test_a_literal_is_checked_against_a_certificate_for_it(
    address: str, literal: str, tmp_path: Path
) -> None:
    authority = _issue("an authority")
    async with _serving(literal, authority, tmp_path) as server:
        response = await _get(address, server, authority)
    assert response.status_code == 204
    assert server.hosts == [httpx.URL(address).netloc.decode()]
