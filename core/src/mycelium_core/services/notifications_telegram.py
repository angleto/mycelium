"""Telegram-aware notification sender (epic #125 P2).

Implements ``NotificationSender`` for the existing dispatch loop in
``services.notifications``. Two halves:

- **Outgoing send**: ``TelegramNotificationSender`` interprets the
  ``target`` it is handed as the Telegram ``chat_id``. The dispatcher reads
  it at send time from the recipient's link
  (``notifications.proved_destination``). The actual HTTP call goes through
  the injectable ``TelegramApi`` Protocol so tests run against a recording
  fake. Other channels are delegated to a wrapped sender (an injected
  email/log/test sender), so the dispatcher pipeline stays a single seam
  rather than fanning into per-channel branches inside ``dispatch_pending``.
- **Pref switched on at link**: ``sync_pref_from_link`` enables the
  telegram preference in the workspace that issued the code, the moment the
  user redeems it, so linking is enough to start receiving. When the user
  unlinks, the preference of that workspace is switched off. Neither stores
  a destination: the chat is the link's, read when a notification is sent,
  so an unlink or a relink takes effect in every workspace at once.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.models.notification import (
    NotificationChannelKind,
    NotificationPref,
)
from mycelium_core.notification_channel import NotificationSender
from mycelium_core.telegram_client import TelegramApi, get_telegram_api

logger = logging.getLogger("mycelium.telegram")


class TelegramNotificationSender:
    """Delegating sender: telegram goes through ``TelegramApi``, the
    rest go through the wrapped sender (typically an email sender or
    a no-op log sender for OSS deploys).

    The wrapped sender stays decoupled from Telegram knowledge, so the
    existing email path is unchanged."""

    def __init__(
        self,
        *,
        fallback: NotificationSender,
        api: TelegramApi | None = None,
    ) -> None:
        self._fallback = fallback
        self._api = api

    def _telegram(self) -> TelegramApi:
        return self._api if self._api is not None else get_telegram_api()

    async def send(
        self,
        *,
        channel: NotificationChannelKind,
        target: str,
        title: str,
        body: str,
    ) -> None:
        if channel is NotificationChannelKind.telegram:
            try:
                chat_id = int(target)
            except (TypeError, ValueError) as exc:
                # Per-item failure: the dispatcher catches and records
                # this on the notification row's ``last_error``.
                raise RuntimeError(f"invalid telegram target {target!r}: {exc}") from exc
            # Title + body on two lines is the conventional Telegram
            # layout (Markdown is not requested -- the body is
            # user-controlled and we deliberately do not let it
            # interpret formatting that could be confusing).
            text_payload = title if not body else f"{title}\n\n{body}"
            await self._telegram().send_message(chat_id=chat_id, text=text_payload)
            return
        await self._fallback.send(channel=channel, target=target, title=title, body=body)


async def sync_pref_from_link(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
) -> NotificationPref:
    """Enable the user's telegram preference in ``org_id``, the workspace
    that issued the redeemed code. Called by the link service the moment a
    ``/start <code>`` succeeds. Idempotent."""
    pref = (
        await session.execute(
            select(NotificationPref).where(
                NotificationPref.org_id == org_id,
                NotificationPref.user_id == user_id,
                NotificationPref.channel == NotificationChannelKind.telegram,
            )
        )
    ).scalar_one_or_none()
    if pref is None:
        pref = NotificationPref(
            org_id=org_id,
            user_id=user_id,
            channel=NotificationChannelKind.telegram,
            enabled=True,
        )
        session.add(pref)
    elif not pref.enabled:
        pref.enabled = True
        pref.version += 1
    await session.flush()
    return pref


async def disable_pref_on_unlink(
    session: AsyncSession, *, org_id: uuid.UUID, user_id: uuid.UUID
) -> None:
    """Switch the user's telegram preference off in ``org_id`` on unlink,
    keeping the row (a relink switches it back on). The preferences of the
    person's other workspaces stay as they are and reach nothing until a
    chat is linked again: their destination is the link, read at send time.
    Idempotent on a non-existent pref."""
    pref = (
        await session.execute(
            select(NotificationPref).where(
                NotificationPref.org_id == org_id,
                NotificationPref.user_id == user_id,
                NotificationPref.channel == NotificationChannelKind.telegram,
            )
        )
    ).scalar_one_or_none()
    if pref is not None and pref.enabled:
        pref.enabled = False
        pref.version += 1
        await session.flush()


__all__ = [
    "TelegramNotificationSender",
    "disable_pref_on_unlink",
    "sync_pref_from_link",
]
