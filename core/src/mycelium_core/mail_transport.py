"""Connections to a mail server: which certificate is accepted, and which address.

Three facts about every IMAP and SMTP connection this server opens, and the one
place each is decided:

- :func:`ascii_host` turns the host somebody typed into the one name that is
  looked up, sent as TLS SNI and verified in the certificate. Left to
  themselves the resolver and ``ssl`` each encode it by IDNA 2003, which makes
  ``stra\u00dfe.example`` into ``strasse.example``: another domain, whose holder
  received the password over valid TLS (measured on Python 3.12.16).
- :func:`verified_tls_context` builds the TLS context. ``imaplib`` and
  ``smtplib`` given no context use ``ssl._create_stdlib_context()``, which
  encrypts and verifies nothing (``CERT_NONE``, measured on Python 3.12.16):
  whoever stands between the two ends presents any certificate and reads the
  password. ``scripts/lint_mail_tls.py`` refuses a call that goes without.
- :class:`PinnedImap` and :class:`PinnedSmtp` connect to addresses that were
  already resolved and judged (``outbound_http.resolve_public``), so there is no
  second lookup for DNS rebinding to answer differently. The name TLS verifies
  is the ASCII name of the host the account names (:func:`ascii_host`), never
  the address.

The system mailer uses the first two and not the third: its relay is named by
whoever deploys, not by a person using the product, and may be on the deploy's
own network.

What this does NOT protect against: a public certificate authority that issues
a certificate for the mail server's name to someone else, and a mail server
that is itself hostile.
"""

from __future__ import annotations

import imaplib
import smtplib
import socket
import ssl
from collections.abc import Callable, Sequence
from typing import Any

import idna
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding


def ascii_host(host: str) -> str:
    """``host`` as the DNS and a certificate write it, or ``UnicodeError``
    when no name can be made of it.

    An ASCII host, an address included, is returned as it is: nothing here
    decodes it, and the resolver and ``ssl`` leave ASCII alone. Any other is
    encoded by IDNA 2008 after the mapping of UTS 46, as browsers do: capitals,
    full-width letters and decomposed accents are read as the letters they
    stand for, and a letter is read the same whatever follows it.

    That last part is where this differs from httpx, which lowercases with
    ``str.lower``: a capital sigma that ends a word becomes the final sigma
    there and the plain one here, two different domains (measured on httpx
    0.28.1 and idna 3.20 with ``\u039f\u0394\u039f\u03a3-x.example``)."""
    return host if host.isascii() else idna.encode(host, uts46=True).decode("ascii")


def verified_tls_context(
    *, trusted_pem: str | None = None, trusted_file: str | None = None
) -> ssl.SSLContext:
    """A context that verifies the server's certificate and its name.

    With neither argument the authorities are the system's. ``trusted_pem`` (a
    certificate the account supplies) or ``trusted_file`` (the authority a
    deploy setting names) REPLACES them: a server that presents a certificate
    of a public authority is then refused too. The certificate given may be the
    server's own rather than an authority's, which is what partial chains
    allow. There is no argument that turns verification off."""
    ctx = ssl.create_default_context(cafile=trusted_file or None, cadata=trusted_pem or None)
    if trusted_pem or trusted_file:
        ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return ctx


def certificates_only(pem: str) -> str:
    """``pem`` reduced to the certificates in it, or ``ValueError`` when there
    is none. A mail bridge exports its certificate next to its private key: a
    key pasted along with it is dropped here, and so never stored."""
    return "".join(
        cert.public_bytes(Encoding.PEM).decode("ascii")
        for cert in x509.load_pem_x509_certificates(pem.encode())
    )


def _first_that_answers[T](addresses: Sequence[str], connect: Callable[[str], T]) -> T:
    """``connect`` to each address in turn until one answers, as
    ``socket.create_connection`` does for the addresses of a name: a host
    listed under IPv6 too is reached from a network that has only IPv4."""
    failure = OSError("no address to connect to")
    for address in addresses:
        try:
            return connect(address)
        except OSError as exc:
            failure = exc
    raise failure


#: What ``imaplib`` uses when no port is given (its own constant is not typed).
_IMAP_TLS_PORT = 993


class PinnedImap(imaplib.IMAP4_SSL):
    """IMAP over TLS to one of ``addresses``, verified as ``host``.

    ``open`` is the method :mod:`imaplib` documents as the one to override."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        addresses: Sequence[str],
        ssl_context: ssl.SSLContext,
        timeout: float,
    ) -> None:
        self._addresses = addresses
        super().__init__(host, port, ssl_context=ssl_context, timeout=timeout)

    def open(
        self,
        host: str = "",
        port: int | None = None,
        timeout: float | None = None,
    ) -> None:
        self.host = host
        self.port = port or _IMAP_TLS_PORT
        raw = _first_that_answers(
            self._addresses, lambda address: socket.create_connection((address, self.port), timeout)
        )
        # On a refused handshake ``wrap_socket`` closes the socket itself.
        self.sock = self.ssl_context.wrap_socket(raw, server_hostname=host)
        self.file = self.sock.makefile("rb")


class PinnedSmtp(smtplib.SMTP):
    """SMTP to one of ``addresses``; ``starttls`` verifies ``host``, which
    ``smtplib`` keeps from the constructor whatever ``connect`` is given."""

    def __init__(self, host: str, port: int, *, addresses: Sequence[str], timeout: float) -> None:
        self._addresses = addresses
        super().__init__(host, port, timeout=timeout)

    def connect(
        self, host: str = "", port: int = 0, source_address: Any = None
    ) -> tuple[int, bytes]:
        return _first_that_answers(
            self._addresses,
            lambda address: super(PinnedSmtp, self).connect(address, port, source_address),
        )


__all__ = [
    "PinnedImap",
    "PinnedSmtp",
    "ascii_host",
    "certificates_only",
    "verified_tls_context",
]
