"""Web Push ``NotificationSender`` (channel=webpush).

The ``target`` is a JSON-encoded SINGLE subscription
(``{"endpoint": ..., "keys": {"p256dh": ..., "auth": ...}}``); the
dispatcher fans out, calling :meth:`send` once per subscription. Any other
channel is delegated to the wrapped fallback sender, so this composes with
the telegram/email senders as one seam.

The endpoint is a URL a browser handed in a request body, so the send is a
request to a URL a caller chose. It goes out only

- to a push service this deployment delivers to
  (``push_endpoints.endpoint_refusal``), or the sender raises
  :class:`WebPushRefused` and the dispatcher prunes the row;
- over :class:`~mycelium_core.outbound_http.PublicOnlyTransport`: resolved
  once, every address public, connected to the address checked, no redirect
  followed and no proxy from the environment. ``pywebpush.webpush`` used to
  send it through ``requests``, which connects by name and follows
  redirects, so a name that rebound or a 307 to 169.254.169.254 reached the
  network the server sits in.

``pywebpush`` still does the cryptography (RFC 8291 payload encryption) and
``py_vapid`` the VAPID signature (RFC 8292); only the HTTP leaves them.

A 404/410 from the push service means the subscription is permanently gone
-> raise :class:`WebPushGone` so the dispatcher prunes that row.
"""

from __future__ import annotations

import json
import logging
import os
import time
from urllib.parse import urlsplit

import httpx

from mycelium_core.config import Settings, get_settings
from mycelium_core.models.notification import NotificationChannelKind
from mycelium_core.notification_channel import NotificationSender
from mycelium_core.outbound_http import (
    OutboundRefused,
    PublicOnlyTransport,
    Resolve,
    system_resolve,
)
from mycelium_core.push_endpoints import endpoint_refusal

_log = logging.getLogger("mycelium.notifications.webpush")

#: Seconds for one push, connection included. A push service answers in
#: well under a second; the dispatcher runs per item and a stuck one must not
#: hold the tick.
SEND_TIMEOUT_SECONDS = 10.0
#: How long the push service keeps a message for a device that is offline.
#: 0 is what ``pywebpush.webpush`` sent by default, kept as it was.
PUSH_TTL_SECONDS = 0


class WebPushGone(Exception):
    """The push endpoint is permanently gone (404/410); prune the row."""


class WebPushRefused(Exception):
    """The endpoint is not a push service this server delivers to; nothing
    was sent, and the row is pruned. ``reason`` is for the log."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def _vapid_headers(endpoint: str, settings: Settings) -> dict[str, str]:
    # py_vapid through pywebpush, which depends on it and re-exports it.
    from pywebpush import Vapid

    key = settings.vapid_private_key
    # The same two spellings ``pywebpush.webpush`` accepted: a path to a PEM
    # file, or the key itself.
    vapid = (
        Vapid.from_file(private_key_file=key)
        if os.path.isfile(key)
        else Vapid.from_string(private_key=key)
    )
    parts = urlsplit(endpoint)
    claims = {
        "sub": settings.vapid_subject,
        "aud": f"{parts.scheme}://{parts.netloc}",
        "exp": int(time.time()) + 12 * 60 * 60,
    }
    return dict(vapid.sign(claims))


def _encrypt(subscription: dict[str, object], payload: bytes) -> bytes:
    from pywebpush import WebPusher

    body = WebPusher(subscription).encode(payload, "aes128gcm").get("body")
    if not isinstance(body, bytes):
        raise RuntimeError("web push encryption produced no body")
    return body


class WebPushNotificationSender:
    """Delegating sender: webpush is encrypted and signed here and POSTed over
    the public-only transport, everything else goes through the wrapped
    fallback (telegram-over-email). ``inner`` and ``resolve`` are the
    transport's seams: a test passes a fake network and a fake resolver, and
    the checks in between are the real ones."""

    def __init__(
        self,
        *,
        fallback: NotificationSender,
        inner: httpx.AsyncBaseTransport | None = None,
        resolve: Resolve = system_resolve,
    ) -> None:
        self._fallback = fallback
        self._inner = inner
        self._resolve = resolve

    async def send(
        self,
        *,
        channel: NotificationChannelKind,
        target: str,
        title: str,
        body: str,
    ) -> None:
        if channel is not NotificationChannelKind.webpush:
            await self._fallback.send(channel=channel, target=target, title=title, body=body)
            return
        settings = get_settings()
        subscription = json.loads(target)
        endpoint = str(subscription.get("endpoint", ""))
        refusal = endpoint_refusal(endpoint, settings.webpush_push_service_hosts)
        if refusal is not None:
            raise WebPushRefused(refusal)
        if not settings.vapid_configured:
            # Per-item failure recorded by the dispatcher; safe default when
            # VAPID is not set up on this deploy.
            raise RuntimeError("web push is not configured")
        content = _encrypt(subscription, json.dumps({"title": title, "body": body}).encode())
        headers = {
            **_vapid_headers(endpoint, settings),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(PUSH_TTL_SECONDS),
        }
        transport = PublicOnlyTransport(self._inner, resolve=self._resolve)
        try:
            async with httpx.AsyncClient(
                transport=transport,
                timeout=SEND_TIMEOUT_SECONDS,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                resp = await client.post(endpoint, content=content, headers=headers)
        except OutboundRefused as exc:
            # The reason names addresses: logged, never stored where the app
            # shows it. The row is kept: the host is a push service's, and
            # what it resolves to now is the resolver's answer, not the
            # subscription's fault.
            _log.warning("web push destination refused: %s", exc.reason)
            raise RuntimeError("unsafe destination: not a public https address") from None
        if resp.status_code in (404, 410):
            raise WebPushGone(f"push service answered {resp.status_code}")
        if not 200 <= resp.status_code < 300:
            # A 3xx lands here too: a redirect is a second URL nobody
            # checked, and it is not followed.
            raise RuntimeError(f"push service answered {resp.status_code}")


__all__ = [
    "PUSH_TTL_SECONDS",
    "SEND_TIMEOUT_SECONDS",
    "WebPushGone",
    "WebPushNotificationSender",
    "WebPushRefused",
]
