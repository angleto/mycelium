"""A channel that fails as a whole is reported to the person on their other
channels, and logged (task ee2e7db3).

On 15 December 2026 every email notification of production had been failing
for at least 14 days, first with ``[Errno 101] Network is unreachable`` and
then with SMTP ``535 Invalid credentials``, while every Telegram copy of the
same notifications arrived. Nothing told anyone: each email row said
``failed`` and nobody reads that table.

The SMTP half runs against a real socket: a closed port and a scripted SMTP
server on 127.0.0.1, so the classification is tested on what ``smtplib``
actually raises rather than on exceptions the test constructs.

Observed on 2.6 at ad90c50c (before this change): the module fails to
collect on the missing ``MailTransportError``; with that name shimmed, the
closed-port and the 535 tests fail (the transport's own exception escapes
unclassified) and the dispatch test finds no warning row. The three tests that
nothing must be warned about pass on both sides: they bound the change, they
do not pin the defect.
"""

from __future__ import annotations

import logging
import smtplib
import socket
import socketserver
import threading
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import select

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.notification import (
    Notification,
    NotificationChannelKind,
    NotificationStatus,
)
from mycelium_core.models.telegram import TelegramLink
from mycelium_core.services import notifications as nf
from mycelium_core.services.auth import signup
from mycelium_core.services.mailer import (
    MailTransportError,
    OutboundEmail,
    SmtpMailer,
    set_mailer,
)
from mycelium_core.services.notification_sender import EmailNotificationSender
from mycelium_core.services.notifications_telegram import TelegramNotificationSender

# --- the SMTP edge --------------------------------------------------------


class _ScriptedSmtp(socketserver.StreamRequestHandler):
    """A minimal SMTP server: advertises AUTH, then answers AUTH and RCPT
    with the codes the server was built with."""

    def handle(self) -> None:
        server = self.server
        assert isinstance(server, _SmtpServer)
        self.wfile.write(b"220 test ESMTP\r\n")
        while line := self.rfile.readline():
            verb = line.split(b" ", 1)[0].strip().upper()
            if verb == b"EHLO":
                self.wfile.write(b"250-test\r\n250 AUTH PLAIN LOGIN\r\n")
            elif verb == b"AUTH":
                self.wfile.write(server.auth_reply)
            elif verb == b"MAIL":
                self.wfile.write(b"250 ok\r\n")
            elif verb == b"RCPT":
                self.wfile.write(server.rcpt_reply)
            elif verb == b"RSET":
                self.wfile.write(b"250 ok\r\n")
            elif verb == b"QUIT":
                self.wfile.write(b"221 bye\r\n")
                return
            else:
                self.wfile.write(b"502 not here\r\n")


class _SmtpServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, *, auth_reply: bytes, rcpt_reply: bytes) -> None:
        self.auth_reply = auth_reply
        self.rcpt_reply = rcpt_reply
        super().__init__(("127.0.0.1", 0), _ScriptedSmtp)


@pytest.fixture
def smtp_server(request: pytest.FixtureRequest) -> Iterator[_SmtpServer]:
    auth_reply, rcpt_reply = request.param
    server = _SmtpServer(auth_reply=auth_reply, rcpt_reply=rcpt_reply)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _mailer(port: int) -> SmtpMailer:
    return SmtpMailer(
        host="127.0.0.1",
        port=port,
        username="project-id",
        password="not-a-secret",
        sender="Mycelium <no-reply@example.test>",
        starttls=False,
        timeout_seconds=5,
    )


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
    return port


_MSG = OutboundEmail(to="person@example.test", subject="s", body="b")


async def test_a_relay_that_cannot_be_reached_is_a_transport_error() -> None:
    with pytest.raises(MailTransportError, match="ConnectionRefusedError"):
        await _mailer(_closed_port()).send(_MSG)


@pytest.mark.parametrize(
    "smtp_server", [(b"535 5.7.8 Invalid credentials\r\n", b"250 ok\r\n")], indirect=True
)
async def test_a_refused_login_is_a_transport_error(smtp_server: _SmtpServer) -> None:
    with pytest.raises(MailTransportError, match="535"):
        await _mailer(smtp_server.server_address[1]).send(_MSG)


@pytest.mark.parametrize(
    "smtp_server",
    [(b"235 2.7.0 ok\r\n", b"550 5.1.1 no such user\r\n")],
    indirect=True,
)
async def test_a_refused_recipient_is_not_a_transport_error(smtp_server: _SmtpServer) -> None:
    with pytest.raises(smtplib.SMTPRecipientsRefused):
        await _mailer(smtp_server.server_address[1]).send(_MSG)


# --- the dispatcher -------------------------------------------------------


class _FailingMailer:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def send(self, message: OutboundEmail) -> None:
        raise self.exc


class _FakeTg:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_message(self, *, chat_id: int, text: str) -> None:
        self.sent.append(text)


def _sender(tg: _FakeTg) -> TelegramNotificationSender:
    """The production chain without Web Push: Telegram through a fake Bot
    API, email through the real adapter over whatever ``set_mailer`` holds."""
    return TelegramNotificationSender(
        fallback=EmailNotificationSender(),
        api=tg,  # type: ignore[arg-type]  # only send_message is used
    )


async def _person(*, telegram: bool) -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="CU",
        )
    org, user = r.org_id, r.user_id
    async with tenant_session(str(org), str(user)) as s:
        channels = [NotificationChannelKind.email]
        if telegram:
            # Stands for a completed link flow (test_telegram_link.py).
            s.add(TelegramLink(user_id=user, chat_id=uuid.uuid4().int & 0xFFFFFFFF))
            await s.flush()
            channels.append(NotificationChannelKind.telegram)
        for channel in channels:
            await nf.set_pref(s, org_id=org, actor_id=user, channel=channel, enabled=True)
    return org, user


async def _email(org: uuid.UUID, user: uuid.UUID, key: str) -> None:
    async with tenant_session(str(org), str(user)) as s:
        await nf.enqueue(
            s,
            org_id=org,
            actor_id=user,
            user_id=user,
            channel=NotificationChannelKind.email,
            kind="test",
            title=key,
            body="b",
            dedupe_key=f"cu:{key}",
        )


async def _dispatch(org: uuid.UUID, user: uuid.UUID, tg: _FakeTg) -> None:
    async with tenant_session(str(org), str(user)) as s:
        await nf.dispatch_pending(s, org_id=org, actor_id=user, sender=_sender(tg))


async def _rows(org: uuid.UUID, user: uuid.UUID) -> list[Notification]:
    async with tenant_session(str(org), str(user)) as s:
        return list(
            (await s.execute(select(Notification).where(Notification.org_id == org)))
            .scalars()
            .all()
        )


async def test_a_broken_channel_warns_the_person_on_another_once_a_day(
    caplog: pytest.LogCaptureFixture,
) -> None:
    org, user = await _person(telegram=True)
    set_mailer(_FailingMailer(MailTransportError("SMTPAuthenticationError: (535, 'bad')")))
    tg = _FakeTg()
    await _email(org, user, "first")
    with caplog.at_level(logging.WARNING, logger=nf.logger.name):
        await _dispatch(org, user, tg)

    rows = await _rows(org, user)
    first = next(r for r in rows if r.title == "first")
    assert first.status is NotificationStatus.failed
    assert first.last_error is not None and "535" in first.last_error
    warnings = [r for r in rows if r.kind == nf.CHANNEL_UNAVAILABLE_KIND]
    assert [(w.channel, w.status) for w in warnings] == [
        (NotificationChannelKind.telegram, NotificationStatus.pending)
    ]
    assert "email" in warnings[0].title and "535" in warnings[0].body
    assert any(
        "notification channel email unavailable" in r.getMessage() and "535" in r.getMessage()
        for r in caplog.records
    )

    # The next pass delivers the warning on Telegram; a second email that
    # fails the same day does not queue a second warning.
    await _email(org, user, "second")
    await _dispatch(org, user, tg)
    assert len(tg.sent) == 1 and "535" in tg.sent[0]
    warnings = [r for r in await _rows(org, user) if r.kind == nf.CHANNEL_UNAVAILABLE_KIND]
    assert len(warnings) == 1 and warnings[0].status is NotificationStatus.sent


async def test_a_refused_recipient_warns_nobody() -> None:
    org, user = await _person(telegram=True)
    set_mailer(
        _FailingMailer(smtplib.SMTPRecipientsRefused({"x@example.test": (550, b"no such user")}))
    )
    await _email(org, user, "one")
    await _dispatch(org, user, _FakeTg())
    rows = await _rows(org, user)
    assert [r.status for r in rows if r.title == "one"] == [NotificationStatus.failed]
    assert not [r for r in rows if r.kind == nf.CHANNEL_UNAVAILABLE_KIND]


async def test_a_person_with_only_the_broken_channel_gets_no_warning_on_it() -> None:
    org, user = await _person(telegram=False)
    set_mailer(_FailingMailer(MailTransportError("OSError: [Errno 101] Network is unreachable")))
    await _email(org, user, "one")
    await _dispatch(org, user, _FakeTg())
    rows = await _rows(org, user)
    assert [r.status for r in rows if r.title == "one"] == [NotificationStatus.failed]
    assert not [r for r in rows if r.kind == nf.CHANNEL_UNAVAILABLE_KIND]
