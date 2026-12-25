"""Which certificate and which address a mail connection accepts (tasks 54e9805d
and dff3c88c).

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

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from mycelium_core.config import Settings
from mycelium_core.email_connector import ImapSmtpConnector, OutgoingMessage, connector_for
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.mail_transport import certificates_only, verified_tls_context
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
    expired: bool = False,
) -> _Issued:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)])
    until = _NOW - dt.timedelta(days=1) if expired else _NOW + dt.timedelta(days=2)
    san: x509.GeneralName = (
        x509.IPAddress(ipaddress.ip_address(address)) if address else x509.DNSName(subject)
    )
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(by.cert.subject if by else name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(_NOW - dt.timedelta(days=30))
        .not_valid_after(until)
        .add_extension(x509.SubjectAlternativeName([san]), critical=False)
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
    it, ``connections`` how many sockets it accepted."""

    protocol: str
    context: ssl.SSLContext
    received: list[str] = field(default_factory=list)
    connections: int = 0

    def __post_init__(self) -> None:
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


async def _connect(kind: str, port: int, *, trusted: str | None, tmp_path: Path) -> None:
    """Open the connection ``kind`` to the local server under the name
    ``mail.example.test``, trusting ``trusted`` or, without it, the system."""
    if kind == "mailer":
        await SmtpMailer(
            host=_NAME,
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
        _account(_NAME, port, trusted), "not-a-secret", allow_loopback=True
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
