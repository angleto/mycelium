"""System (transactional) mailer seam (W1b; ADR-0024).

Distinct from the F5 email connector (tenant IMAP/SMTP accounts): this
sends *platform* mail (email verification, password reset). Pluggable
Protocol with a logging default so a self-hosted dev install works
without SMTP; tests inject a fake. A real SMTP/provider impl plugs in
the same way.

The default ``_mailer`` is the ``LogMailer``; the real app/worker swap
in the configured transport at startup via ``build_system_mailer`` +
``set_mailer`` (see ``mycelium_api.app`` lifespan and ``mycelium_worker.main``).
The SMTP transport is stdlib-only (``smtplib`` + ``email.message``),
run off the event loop with ``asyncio.to_thread`` because ``smtplib``
is blocking. Production uses Scaleway TEM over STARTTLS on port 2587: the
cluster drops outbound 25, 465 and 587 (measured 15 December 2026, task
ee2e7db3), and the relay listens on 2587 for that reason.

A failure of the transport as a whole is raised as ``MailTransportError``;
a refusal of the message or its recipient keeps smtplib's own exception.
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from typing import TYPE_CHECKING, Protocol

from mycelium_core.mail_transport import ascii_host, verified_tls_context

if TYPE_CHECKING:
    from mycelium_core.config import Settings

logger = logging.getLogger("mycelium.mailer")


class MailTransportError(Exception):
    """The relay could not be used at all: no connection, no TLS, refused
    login, refused sender, dropped session. Every message fails the same way
    until the deploy is fixed, so it says nothing about the recipient."""


@dataclass(frozen=True, slots=True)
class OutboundEmail:
    to: str
    subject: str
    body: str


class SystemMailer(Protocol):
    async def send(self, message: OutboundEmail) -> None: ...


class LogMailer:
    """Default: log instead of sending. The verification/reset link is
    in the body, so a dev without SMTP can still complete the flow."""

    async def send(self, message: OutboundEmail) -> None:
        logger.info("system-email to=%s subject=%s", message.to, message.subject)


class SmtpMailer:
    """Real transport: stdlib SMTP (Scaleway TEM relay in prod).

    ``smtplib`` is blocking, so the network call runs in a worker thread
    via ``asyncio.to_thread``. STARTTLS is used when ``starttls`` (587 /
    TEM), and the relay's certificate is verified for ``host`` against the
    system's authorities, or against ``ca_file`` alone when the deploy names
    one; ``login`` is issued only when a username is configured (an
    unauthenticated relay is valid). The relay's name is turned into its
    ASCII name once, when the mailer is built, and a name no DNS name can be
    made of stops the process there. Constructed only when SMTP is
    configured (``build_system_mailer``); the existing ``LogMailer``
    path and every test that injects a fake are untouched.
    """

    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str,
        password: str,
        sender: str,
        starttls: bool,
        timeout_seconds: float,
        ca_file: str = "",
    ) -> None:
        self._host = ascii_host(host)
        self._port = port
        self._username = username
        self._password = password
        self._sender = sender
        self._starttls = starttls
        self._timeout = timeout_seconds
        self._ca_file = ca_file

    def _build(self, message: OutboundEmail) -> EmailMessage:
        mime = EmailMessage()
        mime["From"] = self._sender
        mime["To"] = message.to
        mime["Subject"] = message.subject
        mime.set_content(message.body)
        return mime

    def _send_sync(self, message: OutboundEmail) -> None:
        mime = self._build(message)
        try:
            with smtplib.SMTP(self._host, self._port, timeout=self._timeout) as smtp:
                if self._starttls:
                    smtp.starttls(context=verified_tls_context(trusted_file=self._ca_file))
                if self._username:
                    smtp.login(self._username, self._password)
                smtp.send_message(mime)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError):
            # The relay is up and refused this recipient or this message.
            raise
        except (smtplib.SMTPException, OSError) as exc:
            # OSError covers the socket layer (Errno 101, refused, timeout)
            # and TLS, where a certificate that does not verify says so before
            # anything is sent; SMTPException what is left: login, sender, a
            # dropped session, a server without STARTTLS.
            raise MailTransportError(f"{type(exc).__name__}: {exc}") from exc

    async def send(self, message: OutboundEmail) -> None:
        await asyncio.to_thread(self._send_sync, message)


def build_system_mailer(settings: Settings) -> SystemMailer:
    """Select the transport from config. SMTP iff host+from are set
    (validated fail-closed in ``config``); otherwise the safe dev/OSS
    default ``LogMailer``. Does not touch the process-global -- the
    caller (startup wiring or a test) decides via ``set_mailer``."""
    if settings.smtp_configured:
        return SmtpMailer(
            host=settings.smtp_host,
            port=settings.smtp_port,
            username=settings.smtp_username,
            password=settings.smtp_password,
            sender=settings.smtp_from,
            starttls=settings.smtp_starttls,
            timeout_seconds=settings.smtp_timeout_seconds,
            ca_file=settings.smtp_ca_file,
        )
    return LogMailer()


_mailer: SystemMailer = LogMailer()


def get_mailer() -> SystemMailer:
    return _mailer


def set_mailer(mailer: SystemMailer) -> None:
    """Injection seam (tests, or a real SMTP/provider implementation)."""
    global _mailer
    _mailer = mailer
