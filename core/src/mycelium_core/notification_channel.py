"""Notification channel abstraction (FR-12).

One Protocol + injectable factory, the same seam pattern as the email
connector. v1 channels: Telegram and email (reference senders lazily
imported / SMTP-based; CI injects a recording fake). Per-user channel
prefs and dedupe are enforced in the service, not here.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, runtime_checkable

from mycelium_core.models.notification import NotificationChannelKind


class ChannelUnavailable(Exception):
    """The channel itself could not carry the message, whoever it was for:
    the relay is unreachable, refuses this deploy's credentials, or drops
    the connection. A sender raises it instead of the transport's own error
    so the dispatcher can tell a broken channel, which every person on it
    shares and nobody on it can see, from a destination that refused one
    message, which is that person's alone.

    Found on 15 December 2026: every email notification of production had
    failed for at least 14 days (Errno 101, then SMTP 535) and the only
    record was ``failed`` on each row (task ee2e7db3)."""

    def __init__(self, channel: NotificationChannelKind, reason: str) -> None:
        super().__init__(reason)
        self.channel = channel
        self.reason = reason


@runtime_checkable
class NotificationSender(Protocol):
    async def send(
        self, *, channel: NotificationChannelKind, target: str, title: str, body: str
    ) -> None: ...


class DefaultSender:
    """Reference sender. Telegram via bot API / email via SMTP are
    wired at deploy time; not exercised in CI (the deterministic
    enqueue/dispatch/dedupe logic is)."""

    async def send(  # pragma: no cover - network
        self, *, channel: NotificationChannelKind, target: str, title: str, body: str
    ) -> None:
        raise RuntimeError("configure a concrete notification sender at deploy time")


_override: Callable[[], NotificationSender] | None = None


def set_sender_override(fn: Callable[[], NotificationSender] | None) -> None:
    """Test seam: inject a recording in-memory sender."""
    global _override
    _override = fn


def get_sender() -> NotificationSender:
    return _override() if _override is not None else DefaultSender()
