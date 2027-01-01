"""Which certificate and which address a mail connection accepts, and under
which name (tasks 54e9805d, dff3c88c and 949cfea3).

Every case runs the production client against a server on this machine that
speaks real TLS, and reads what reached the server. Three connections open TLS:
IMAP and SMTP of a person's account (``email_connector``) and SMTP of the
system mailer (``services.mailer``).

Seen failing on 983e654b, the revision before the fix, its two modules made to
ignore the new arguments:

- a certificate of an unknown authority, a self-signed one, one for another name
  and an expired one were accepted by all three, and the server read the login
  (twelve cases, none raised);
- IMAP and SMTP opened a socket to every internal address listed below, and the
  name that rebinds reached the loopback on its second lookup.

Seen failing on 5159dbb21, the revision before a host had one ASCII name, given
an ``ascii_host`` that returns its argument and that nothing there calls, so
that this file imports (49 cases, those that only call ``ascii_host`` left out):

- for a host typed with a sharp s, a final sigma or a zero-width joiner, all
  three connections looked up and announced the name IDNA 2003 makes of it, its
  holder read the login, and the holder of the name typed was refused (36);
- IMAP and SMTP opened a socket for five hosts no name can be made of (10);
- a certificate refusal gave the host as typed, not the name verified (2);
- the system mailer was built with a relay no name can be made of (1).
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import socket
import ssl
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from mycelium_core.config import Settings
from mycelium_core.email_connector import ImapSmtpConnector, OutgoingMessage, connector_for
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.mail_transport import ascii_host, certificates_only, verified_tls_context
from mycelium_core.models.email import EmailAccount, EmailProvider
from mycelium_core.services.mailer import (
    MailTransportError,
    OutboundEmail,
    SmtpMailer,
    build_system_mailer,
)

_NAME = "mail.example.test"
_OTHER_NAME = "other.example.test"
_NOW = dt.datetime.now(tz=dt.UTC)


# --- certificates ------------------------------------------------------------


@dataclass(frozen=True)
class _Issued:
    cert: x509.Certificate
    key: ec.EllipticCurvePrivateKey

    @property
    def pem(self) -> str:
        return self.cert.public_bytes(serialization.Encoding.PEM).decode()

    @property
    def key_pem(self) -> str:
        return self.key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()


def _issue(
    subject: str,
    *,
    by: _Issued | None = None,
    authority: bool = False,
    address: str | None = None,
    also: str | None = None,
    expired: bool = False,
) -> _Issued:
    """A certificate for ``subject``, or for ``address`` alone when given, and
    for the name ``also`` as well."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)])
    until = _NOW - dt.timedelta(days=1) if expired else _NOW + dt.timedelta(days=2)
    san: list[x509.GeneralName] = [
        x509.IPAddress(ipaddress.ip_address(address)) if address else x509.DNSName(subject)
    ]
    if also:
        san.append(x509.DNSName(also))
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(by.cert.subject if by else name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(_NOW - dt.timedelta(days=30))
        .not_valid_after(until)
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .add_extension(x509.BasicConstraints(ca=authority, path_length=None), critical=True)
        .sign(by.key if by else key, hashes.SHA256())
    )
    return _Issued(cert, key)


_CA = _issue("the authority the account names", authority=True)
_STRANGER = _issue("an authority nobody named", authority=True)


# --- servers -----------------------------------------------------------------


@dataclass
class _Server:
    """One mail server on 127.0.0.1. ``received`` is every line a client sent
    it, ``connections`` how many sockets it accepted, ``sni`` the name in each
    ClientHello as it travelled, ``None`` where the client sent none."""

    protocol: str
    context: ssl.SSLContext
    received: list[str] = field(default_factory=list)
    connections: int = 0
    sni: list[str | None] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.context.sni_callback = lambda _socket, name, _context: self.sni.append(name)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        # ``shutdown`` is what wakes a thread blocked in ``accept`` on Linux.
        self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()
        self._thread.join(timeout=10)

    @property
    def credentials_seen(self) -> bool:
        return any("LOGIN" in line or "AUTH" in line for line in self.received)

    def _serve(self) -> None:
        while True:
            try:
                raw, _ = self._listener.accept()
            except OSError:
                return
            self.connections += 1
            raw.settimeout(10)
            try:
                if self.protocol == "imap":
                    self._imap(raw)
                else:
                    self._smtp(raw)
            except OSError:
                pass  # the client refused the certificate or hung up
            finally:
                raw.close()

    def _imap(self, raw: socket.socket) -> None:
        with self.context.wrap_socket(raw, server_side=True) as tls:
            reader = tls.makefile("rb")
            tls.sendall(b"* OK ready\r\n")
            while line := reader.readline():
                text = line.decode().strip()
                self.received.append(text)
                tag, _, command = text.partition(" ")
                verb = command.split(" ", 1)[0].upper()
                untagged = {
                    "CAPABILITY": b"* CAPABILITY IMAP4REV1\r\n",
                    "SELECT": b"* 1 EXISTS\r\n* OK [UIDVALIDITY 7] ok\r\n",
                    "LOGOUT": b"* BYE\r\n",
                }.get(verb, b"")
                if command.upper().startswith("UID SEARCH"):
                    untagged = b"* SEARCH 1\r\n"
                elif command.upper().startswith("UID FETCH"):
                    mail = b"From: a@example.test\r\nSubject: hello\r\n\r\nbody\r\n"
                    untagged = b"* 1 FETCH (UID 1 RFC822 {%d}\r\n%s)\r\n" % (len(mail), mail)
                tls.sendall(untagged + f"{tag} OK done\r\n".encode())
                if verb == "LOGOUT":
                    return

    def _smtp(self, raw: socket.socket) -> None:
        conn: socket.socket = raw
        conn.sendall(b"220 ready\r\n")
        reader = conn.makefile("rb")
        encrypted = False
        in_data = False
        while line := reader.readline():
            text = line.decode().strip()
            self.received.append(text)
            if in_data:
                if text == ".":
                    in_data = False
                    conn.sendall(b"250 queued\r\n")
                continue
            verb = text.split(" ", 1)[0].upper()
            if verb == "EHLO":
                offer = b"AUTH PLAIN" if encrypted else b"STARTTLS"
                conn.sendall(b"250-hello\r\n250 " + offer + b"\r\n")
            elif verb == "STARTTLS":
                conn.sendall(b"220 go\r\n")
                conn = self.context.wrap_socket(raw, server_side=True)
                reader = conn.makefile("rb")
                encrypted = True
            elif verb == "AUTH":
                conn.sendall(b"235 ok\r\n")
            elif verb == "DATA":
                in_data = True
                conn.sendall(b"354 go\r\n")
            elif verb == "QUIT":
                conn.sendall(b"221 bye\r\n")
                conn.close()
                return
            else:
                conn.sendall(b"250 ok\r\n")


def _resolver(monkeypatch: pytest.MonkeyPatch, *answers: str, then: str) -> None:
    """The system's resolver answers ``answers`` for the server's name, one a
    lookup, and ``then`` ever after. A literal is itself, as it is for real:
    ``socket.create_connection`` asks for one too."""
    left = iter(answers)

    def lookup(host: str, port: int, *_rest: object, **_kw: object) -> list[object]:
        address = next(left, then) if host == _NAME else host
        address = "127.0.0.1" if address == "localhost" else address
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)


@pytest.fixture
def serve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[object]:
    """Starts a server; its name, ``mail.example.test``, is on the loopback."""
    _resolver(monkeypatch, then="127.0.0.1")
    running: list[_Server] = []

    def start(protocol: str, shown: _Issued) -> _Server:
        (tmp_path / "cert.pem").write_text(shown.pem)
        (tmp_path / "key.pem").write_text(shown.key_pem)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(tmp_path / "cert.pem", tmp_path / "key.pem")
        server = _Server(protocol, ctx)
        running.append(server)
        return server

    yield start
    for server in running:
        server.close()


# --- the three connections ---------------------------------------------------


def _account(host: str, port: int, certificate: str | None = None) -> EmailAccount:
    return EmailAccount(
        provider=EmailProvider.imap_generic,
        email_address="person@example.test",
        imap_host=host,
        imap_port=port,
        smtp_host=host,
        smtp_port=port,
        server_certificate=certificate,
    )


_LETTER = OutgoingMessage(to_addrs=["b@example.test"], subject="s", body_text="b")


def _ca_file(tmp_path: Path, trusted: str | None) -> str:
    if trusted is None:
        return ""
    path = tmp_path / "ca.pem"
    path.write_text(trusted)
    return str(path)


async def _connect(
    kind: str, port: int, *, trusted: str | None, tmp_path: Path, host: str = _NAME
) -> None:
    """Open the connection ``kind`` to the local server under the name
    ``host``, trusting ``trusted`` or, without it, the system."""
    if kind == "mailer":
        await SmtpMailer(
            host=host,
            port=port,
            username="relay-user",
            password="not-a-secret",
            sender="no-reply@example.test",
            starttls=True,
            timeout_seconds=10,
            ca_file=_ca_file(tmp_path, trusted),
        ).send(OutboundEmail(to="b@example.test", subject="s", body="b"))
        return
    connector = ImapSmtpConnector(
        _account(host, port, trusted), "not-a-secret", allow_loopback=True
    )
    if kind == "imap":
        assert [m.subject for m in await connector.fetch()] == ["hello"]
    else:
        await connector.send(_LETTER)


def _protocol(kind: str) -> str:
    return "imap" if kind == "imap" else "smtp"


_KINDS = pytest.mark.parametrize("kind", ["imap", "smtp", "mailer"])


@_KINDS
@pytest.mark.parametrize("case", ["unknown authority", "self-signed", "another name", "expired"])
async def test_a_certificate_that_does_not_verify_ends_before_the_password(
    serve, kind: str, case: str, tmp_path: Path
) -> None:
    shown, trusted, said = {
        "unknown authority": (_issue(_NAME, by=_STRANGER), _CA.pem, "issuer"),
        "self-signed": (_issue(_NAME), None, "self-signed"),
        "another name": (_issue(_OTHER_NAME, by=_CA), _CA.pem, "mismatch"),
        "expired": (_issue(_NAME, by=_CA, expired=True), _CA.pem, "expired"),
    }[case]
    server = serve(_protocol(kind), shown)

    with pytest.raises((DomainError, MailTransportError)) as refused:
        await _connect(kind, server.port, trusted=trusted, tmp_path=tmp_path)

    assert server.connections == 1
    assert not server.credentials_seen, server.received
    # The error says the certificate is the problem, and which.
    assert "certificate" in str(refused.value)
    assert said in str(refused.value).lower()
    if isinstance(refused.value, DomainError):
        assert refused.value.code is MessageCode.EMAIL_CERTIFICATE_REFUSED
        assert refused.value.params["host"] == _NAME


@_KINDS
@pytest.mark.parametrize("case", ["the authority", "the server's own", "a self-signed one"])
async def test_the_certificate_named_is_enough(serve, kind: str, case: str, tmp_path: Path) -> None:
    signed, self_signed = _issue(_NAME, by=_CA), _issue(_NAME)
    shown, trusted = {
        "the authority": (signed, _CA.pem),
        "the server's own": (signed, signed.pem),
        "a self-signed one": (self_signed, self_signed.pem),
    }[case]
    server = serve(_protocol(kind), shown)

    await _connect(kind, server.port, trusted=trusted, tmp_path=tmp_path)

    assert server.credentials_seen


async def test_a_bridge_on_this_machine_is_verified_by_its_address(serve) -> None:
    """The shape a local bridge has: self-signed, an authority of itself, valid
    for the address 127.0.0.1 and no name."""
    bridge = _issue("127.0.0.1", authority=True, address="127.0.0.1")
    server = serve("imap", bridge)
    account = _account("127.0.0.1", server.port, bridge.pem)
    connector = ImapSmtpConnector(account, "not-a-secret", allow_loopback=True)
    assert len(await connector.fetch()) == 1

    account.imap_host = "localhost"  # a name the certificate does not carry
    with pytest.raises(DomainError) as refused:
        await connector.fetch()
    assert refused.value.code is MessageCode.EMAIL_CERTIFICATE_REFUSED


def test_a_named_certificate_replaces_the_systems_authorities() -> None:
    assert verified_tls_context().verify_mode is ssl.CERT_REQUIRED
    assert verified_tls_context().check_hostname
    only = verified_tls_context(trusted_pem=_CA.pem)
    assert only.verify_mode is ssl.CERT_REQUIRED
    assert only.check_hostname
    assert [dict(c["subject"][0])["commonName"] for c in only.get_ca_certs()] == [
        "the authority the account names"
    ]


def test_a_private_key_pasted_with_the_certificate_is_not_kept() -> None:
    mine = _issue(_NAME)
    assert certificates_only(mine.key_pem + mine.pem) == mine.pem
    with pytest.raises(ValueError, match=r"."):
        certificates_only(mine.key_pem)


# --- the address -------------------------------------------------------------


@pytest.fixture
def dialled(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every address a socket is asked to connect to. None but the loopback is
    really reached: a public one is recorded and then does not answer."""
    addresses: list[str] = []
    real = socket.socket.connect

    def connect(self: socket.socket, address: tuple[str, int]) -> None:
        addresses.append(address[0])
        if not ipaddress.ip_address(address[0]).is_loopback:
            raise ConnectionRefusedError("recorded, not dialled")
        real(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    return addresses


async def _use(kind: str, connector: ImapSmtpConnector) -> None:
    await (connector.fetch() if kind == "imap" else connector.send(_LETTER))


_ACCOUNT_KINDS = pytest.mark.parametrize("kind", ["imap", "smtp"])
_ELSEWHERE = ["10.0.0.5", "192.168.1.10", "169.254.169.254", "fe80::1", "fd00::1", "0.0.0.0"]  # noqa: S104  an address to refuse, not to bind


@_ACCOUNT_KINDS
@pytest.mark.parametrize("address", ["127.0.0.1", "::1", "::ffff:127.0.0.1", "", *_ELSEWHERE])
async def test_an_internal_address_is_refused_before_a_socket(
    kind: str, address: str, dialled: list[str]
) -> None:
    with pytest.raises(DomainError) as refused:
        await _use(kind, ImapSmtpConnector(_account(address, 1), "not-a-secret"))
    assert refused.value.code is MessageCode.EMAIL_ADDRESS_REFUSED
    assert dialled == []


@_ACCOUNT_KINDS
@pytest.mark.parametrize("name", ["mail..example", f"{'a' * 70}.example"])
async def test_a_name_the_dns_cannot_hold_is_refused_before_a_socket(
    kind: str, name: str, dialled: list[str]
) -> None:
    """Observed on 0d4fdeff: ``UnicodeError``, which no caller of the connector
    expects (task b45f8974)."""
    with pytest.raises(DomainError) as refused:
        await _use(kind, ImapSmtpConnector(_account(name, 1), "not-a-secret"))
    assert refused.value.code is MessageCode.EMAIL_ADDRESS_REFUSED
    assert dialled == []


@_ACCOUNT_KINDS
@pytest.mark.parametrize("address", [*_ELSEWHERE, "64:ff9b::7f00:1", "2002:7f00:1::"])
async def test_a_local_deploy_admits_the_loopback_and_nothing_else(
    kind: str, address: str, dialled: list[str], serve
) -> None:
    with pytest.raises(DomainError) as refused:
        await _use(
            kind, ImapSmtpConnector(_account(address, 1), "not-a-secret", allow_loopback=True)
        )
    assert refused.value.code is MessageCode.EMAIL_ADDRESS_REFUSED
    assert dialled == []

    bridge = _issue("bridge", address="127.0.0.1")
    server = serve(kind, bridge)
    account = _account("127.0.0.1", server.port, bridge.pem)
    await _use(kind, ImapSmtpConnector(account, "not-a-secret", allow_loopback=True))
    assert dialled == ["127.0.0.1"]


@_ACCOUNT_KINDS
async def test_a_name_that_rebinds_never_reaches_the_internal_address(
    kind: str, dialled: list[str], serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first lookup answers a public address, every later one the loopback,
    where a server listens. The first use dials the public address alone, so
    the client did not look the name up again; the second is refused."""
    server = serve(kind, _issue(_NAME, by=_CA))
    _resolver(monkeypatch, "8.8.8.8", then="127.0.0.1")
    connector = ImapSmtpConnector(_account(_NAME, server.port, _CA.pem), "not-a-secret")

    with pytest.raises(OSError, match="recorded"):
        await _use(kind, connector)
    assert dialled == ["8.8.8.8"]
    with pytest.raises(DomainError) as refused:
        await _use(kind, connector)
    assert refused.value.code is MessageCode.EMAIL_ADDRESS_REFUSED
    assert dialled == ["8.8.8.8"]
    assert server.connections == 0


@_ACCOUNT_KINDS
async def test_the_next_address_is_tried_when_one_does_not_answer(
    kind: str, dialled: list[str], serve
) -> None:
    server = serve(kind, _issue(_NAME, by=_CA))

    async def two(_host: str, _port: int) -> list[str]:
        return ["2606:4700::1111", "127.0.0.1"]

    await _use(
        kind,
        ImapSmtpConnector(
            _account(_NAME, server.port, _CA.pem), "not-a-secret", allow_loopback=True, resolve=two
        ),
    )
    assert dialled == ["2606:4700::1111", "127.0.0.1"]


# --- the name ----------------------------------------------------------------

# The host as typed, the name IDNA 2003 makes of it (Python's codec, which the
# resolver and ``ssl`` apply to what is not ASCII) and its own, by IDNA 2008.
_OTHERS_NAME = pytest.mark.parametrize(
    ("typed", "others", "its_own"),
    [
        pytest.param(
            "stra\u00dfe.example", "strasse.example", "xn--strae-oqa.example", id="sharp-s"
        ),
        pytest.param("\u03c2.example", "xn--4xa.example", "xn--3xa.example", id="final-sigma"),
        pytest.param(
            "a\u0915\u094d\u200d\u0937.example",
            "xn--a-uud6hsd.example",
            "xn--a-uud6hsdu96l.example",
            id="joiner",
        ),
    ],
)


@pytest.fixture
def looked_up(serve, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every name the system's resolver is asked for, as it goes to the DNS:
    the real ``getaddrinfo`` encodes what it is given with Python's ``idna``
    codec, and so does this. Any name is on the loopback; an address is itself
    and is not recorded, since nothing is looked up."""
    names: list[str] = []

    def lookup(host: str, port: int, *_rest: object, **_kw: object) -> list[object]:
        wire = host.encode("idna").decode("ascii")
        try:
            address = str(ipaddress.ip_address(wire))
        except ValueError:
            names.append(wire)
            address = "127.0.0.1"
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    return names


@_KINDS
@_OTHERS_NAME
async def test_the_holder_of_another_name_never_reads_the_password(
    serve, looked_up: list[str], kind: str, typed: str, others: str, its_own: str, tmp_path: Path
) -> None:
    server = serve(_protocol(kind), _issue(others, by=_CA))

    with pytest.raises((DomainError, MailTransportError), match="certificate"):
        await _connect(kind, server.port, trusted=_CA.pem, tmp_path=tmp_path, host=typed)

    assert server.connections == 1
    assert not server.credentials_seen, server.received


@_KINDS
@_OTHERS_NAME
async def test_the_holder_of_the_name_typed_is_the_one_logged_in_to(
    serve, looked_up: list[str], kind: str, typed: str, others: str, its_own: str, tmp_path: Path
) -> None:
    server = serve(_protocol(kind), _issue(its_own, by=_CA))

    await _connect(kind, server.port, trusted=_CA.pem, tmp_path=tmp_path, host=typed)

    assert server.credentials_seen


# The next two show a certificate good for both names, so that the connection
# is made whichever one is used and each test reads its own fact alone.


@_KINDS
@_OTHERS_NAME
async def test_the_name_looked_up_is_the_one_typed(
    serve, looked_up: list[str], kind: str, typed: str, others: str, its_own: str, tmp_path: Path
) -> None:
    server = serve(_protocol(kind), _issue(its_own, by=_CA, also=others))

    await _connect(kind, server.port, trusted=_CA.pem, tmp_path=tmp_path, host=typed)

    assert looked_up == [its_own]


@_KINDS
@_OTHERS_NAME
async def test_the_name_tls_announces_is_the_one_typed(
    serve, looked_up: list[str], kind: str, typed: str, others: str, its_own: str, tmp_path: Path
) -> None:
    server = serve(_protocol(kind), _issue(its_own, by=_CA, also=others))

    await _connect(kind, server.port, trusted=_CA.pem, tmp_path=tmp_path, host=typed)

    assert server.sni == [its_own]


@_KINDS
@pytest.mark.parametrize("typed", ["EXAMPLE.COM", "mail_1.example", "xn--strae-oqa.example"])
async def test_an_ascii_name_goes_on_the_wire_as_typed(
    serve, looked_up: list[str], kind: str, typed: str, tmp_path: Path
) -> None:
    server = serve(_protocol(kind), _issue(typed.lower(), by=_CA))

    await _connect(kind, server.port, trusted=_CA.pem, tmp_path=tmp_path, host=typed)

    assert server.credentials_seen
    assert looked_up == [typed]
    assert server.sni == [typed]


@_KINDS
async def test_an_address_is_neither_looked_up_nor_announced(
    serve, looked_up: list[str], kind: str, tmp_path: Path
) -> None:
    server = serve(_protocol(kind), _issue("a bridge", by=_CA, address="127.0.0.1"))

    await _connect(kind, server.port, trusted=_CA.pem, tmp_path=tmp_path, host="127.0.0.1")

    assert server.credentials_seen
    assert looked_up == []
    assert server.sni == [None]


@_KINDS
@pytest.mark.parametrize(
    ("typed", "name"),
    [
        pytest.param("bu\u0308cher.example", "xn--bcher-kva.example", id="decomposed"),
        pytest.param("B\u00dcCHER.EXAMPLE", "xn--bcher-kva.example", id="capitals"),
        pytest.param("\uff45xample.com", "example.com", id="full-width"),
        pytest.param("b\u00fccher\u3002example", "xn--bcher-kva.example", id="ideographic-stop"),
    ],
)
async def test_other_spellings_of_a_name_reach_the_server_they_reached(
    serve, looked_up: list[str], kind: str, typed: str, name: str, tmp_path: Path
) -> None:
    server = serve(_protocol(kind), _issue(name, by=_CA))

    await _connect(kind, server.port, trusted=_CA.pem, tmp_path=tmp_path, host=typed)

    assert server.credentials_seen
    # The DNS reads no case, and 5159dbb21 left the capitals of an ASCII label.
    assert [asked.lower() for asked in looked_up] == [name]


@pytest.mark.parametrize(
    ("typed", "name"),
    [
        ("\u039f\u0394\u039f\u03a3-x.example", "xn---x-k9b7bby.example"),
        ("\u03a3\u03a3.9.example", "xn--4xaa.9.example"),
    ],
)
def test_a_letter_is_read_the_same_whatever_follows_it(typed: str, name: str) -> None:
    """``str.lower`` makes the capital sigma that ends a word a final one,
    which is another domain: ``xn---x-k9b7bbs`` and ``xn--3xab`` here."""
    assert ascii_host(typed) == name


@pytest.mark.parametrize(
    "typed",
    [
        "stra\u00dfe.example",
        "STRA\u1e9eE.example",
        "\u03c2.example",
        "a\u0915\u094d\u200d\u0937.example",
        "\u0646\u0627\u0645\u0647\u200c\u0627\u06cc.example",
        "b\u00fccher.example",
        "B\u00dcCHER.EXAMPLE",
        "b\u00fccher\u3002example",
        "xn--strae-oqa.b\u00fccher.example",
        "a\u023ab.example",
    ],
)
def test_a_mail_server_and_a_url_of_one_host_have_one_name(typed: str) -> None:
    """Two encoders live in this code base, this one and httpx's. They agree
    but for the capital sigma, which the next test pins."""
    assert ascii_host(typed) == httpx.URL(f"https://{typed}").raw_host.decode("ascii")


def test_the_capital_sigma_is_where_httpx_differs() -> None:
    typed = "\u039f\u0394\u039f\u03a3-x.example"
    assert ascii_host(typed) == "xn---x-k9b7bby.example"
    assert httpx.URL(f"https://{typed}").raw_host == b"xn---x-k9b7bbs.example"


@pytest.mark.parametrize("typed", ["", "[::1]", "fe80::1%eth0", "example.com.", "xn--a.example"])
def test_an_ascii_host_is_returned_untouched(typed: str) -> None:
    assert ascii_host(typed) is typed


@_ACCOUNT_KINDS
@pytest.mark.parametrize(
    "typed",
    [
        pytest.param("\U0001f600.example", id="emoji"),
        pytest.param("a\u200db.example", id="bare-joiner"),
        pytest.param("xn--a.b\u00fccher.example", id="malformed-xn-label"),
        pytest.param("b\u00fccher_1.example", id="underscore"),
        pytest.param(" b\u00fccher.example", id="space"),
    ],
)
async def test_a_host_no_name_can_be_made_of_is_refused_before_a_lookup(
    kind: str, typed: str, looked_up: list[str], dialled: list[str]
) -> None:
    connector = ImapSmtpConnector(_account(typed, 1), "not-a-secret", allow_loopback=True)
    with pytest.raises(DomainError) as refused:
        await _use(kind, connector)
    assert refused.value.code is MessageCode.EMAIL_ADDRESS_REFUSED
    assert refused.value.params["host"] == typed
    assert looked_up == []
    assert dialled == []


@_ACCOUNT_KINDS
@pytest.mark.parametrize(
    "typed",
    [
        pytest.param("\uff11\uff12\uff17.0.0.1", id="full-width-digits"),
        pytest.param("\uff11\uff12\uff17\u3002\uff10\u3002\uff10\u3002\uff11", id="and-stops"),
        pytest.param("\uff4c\uff4f\uff43\uff41\uff4c\uff48\uff4f\uff53\uff54", id="localhost"),
        pytest.param("\U0001d7cf\U0001d7d0\U0001d7d5.1", id="bold-digits-short-form"),
    ],
)
async def test_the_loopback_in_other_letters_is_still_refused(
    kind: str, typed: str, looked_up: list[str], dialled: list[str]
) -> None:
    """A guard against regression: refused on 5159dbb21 too, by way of the
    lookup."""
    with pytest.raises(DomainError) as refused:
        await _use(kind, ImapSmtpConnector(_account(typed, 1), "not-a-secret"))
    assert refused.value.code is MessageCode.EMAIL_ADDRESS_REFUSED
    assert dialled == []


@_ACCOUNT_KINDS
async def test_a_certificate_refusal_names_the_name_verified(
    serve, looked_up: list[str], kind: str, tmp_path: Path
) -> None:
    """Not the spelling of the account: when an account stops working, this is
    the one clue to which server it reached."""
    server = serve(kind, _issue(_OTHER_NAME, by=_CA))
    with pytest.raises(DomainError) as refused:
        await _connect(
            kind, server.port, trusted=_CA.pem, tmp_path=tmp_path, host="stra\u00dfe.example"
        )
    assert refused.value.code is MessageCode.EMAIL_CERTIFICATE_REFUSED
    assert refused.value.params["host"] == "xn--strae-oqa.example"


# --- the settings ------------------------------------------------------------

_BASE = {"jwt_secret": "x" * 40, "secret_key": "A" * 43 + "="}


@pytest.mark.parametrize("declared", [False, True])
def test_only_the_deploy_says_it_is_local(declared: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings(**_BASE).local_deploy is False  # type: ignore[arg-type]
    settings = Settings(**_BASE, local_deploy=declared)  # type: ignore[arg-type]
    monkeypatch.setattr("mycelium_core.email_connector.get_settings", lambda: settings)
    connector = connector_for(_account("127.0.0.1", 1), "not-a-secret")
    assert isinstance(connector, ImapSmtpConnector)
    assert connector._allow_loopback is declared


def test_the_deploy_names_its_relays_authority() -> None:
    relay = {"smtp_host": "relay.internal", "smtp_from": "a@example.test"}
    mailer = build_system_mailer(
        Settings(**_BASE, **relay, smtp_ca_file="/etc/relay/ca.pem")  # type: ignore[arg-type]
    )
    assert isinstance(mailer, SmtpMailer)
    assert mailer._ca_file == "/etc/relay/ca.pem"


def test_a_relay_password_is_never_configured_to_travel_in_clear() -> None:
    relay = {"smtp_host": "relay.internal", "smtp_from": "a@example.test", "smtp_starttls": False}
    Settings(**_BASE, **relay)  # type: ignore[arg-type]  # no password, nothing to protect
    with pytest.raises(ValueError, match="in clear"):
        Settings(**_BASE, **relay, smtp_username="u", smtp_password="p")  # type: ignore[arg-type]


def test_a_relay_no_name_can_be_made_of_stops_the_process_at_startup() -> None:
    relay = {"smtp_host": "\U0001f600.example", "smtp_from": "a@example.test"}
    with pytest.raises(UnicodeError):
        build_system_mailer(Settings(**_BASE, **relay))  # type: ignore[arg-type]


@pytest.mark.parametrize("host", ["smtp_relay", "relay.internal"])
def test_a_relay_named_in_ascii_is_kept_as_the_deploy_wrote_it(host: str) -> None:
    mailer = build_system_mailer(
        Settings(**_BASE, smtp_host=host, smtp_from="a@example.test")  # type: ignore[arg-type]
    )
    assert isinstance(mailer, SmtpMailer)
    assert mailer._host == host
