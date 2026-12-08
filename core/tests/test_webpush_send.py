"""The web push send reaches only a push service, at a public address, and
follows no redirect (task fcdd05c4).

``pywebpush.webpush`` sent through ``requests``: it connected by name, so a
name that resolved to a public address when it was checked and to
169.254.169.254 when it was used reached the metadata service; and it
followed redirects, so a push service answering 307 to an internal address
sent the request there. The sender now encrypts and signs with the same
libraries and POSTs over ``outbound_http.PublicOnlyTransport``. These tests
put a fake network and a fake resolver under the real checks.
"""

from __future__ import annotations

import base64
import json
import os
import uuid
from collections.abc import Iterator

import httpx
import pytest
import sqlalchemy as sa
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.notification import NotificationChannelKind
from mycelium_core.outbound_http import OutboundRefused, resolve_public, system_resolve
from mycelium_core.services import notifications as nf
from mycelium_core.services.auth import signup
from mycelium_core.services.notifications_webpush import (
    WebPushGone,
    WebPushNotificationSender,
    WebPushRefused,
)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _vapid_private() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    return _b64(key.private_numbers().private_value.to_bytes(32, "big"))


def _subscription(endpoint: str) -> str:
    """A subscription a real browser could have produced: a P-256 point and a
    16-byte secret, so the encryption runs for real."""
    point = (
        ec.generate_private_key(ec.SECP256R1())
        .public_key()
        .public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    )
    return json.dumps(
        {"endpoint": endpoint, "keys": {"p256dh": _b64(point), "auth": _b64(os.urandom(16))}}
    )


@pytest.fixture(autouse=True)
def _vapid(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("MYCELIUM_VAPID_PUBLIC_KEY", "unused-by-the-sender")
    monkeypatch.setenv("MYCELIUM_VAPID_PRIVATE_KEY", _vapid_private())
    monkeypatch.setenv("MYCELIUM_VAPID_SUBJECT", "mailto:ops@example.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class RecordingWebPush:
    def __init__(self) -> None:
        self.endpoints: list[str] = []

    async def send(
        self, *, channel: NotificationChannelKind, target: str, title: str, body: str
    ) -> None:
        self.endpoints.append(json.loads(target)["endpoint"])


class Network(httpx.AsyncBaseTransport):
    """Records every request that would leave the process, answers ``status``
    (with ``location`` for a redirect)."""

    def __init__(self, status: int = 201, location: str | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.status = status
        self.location = location

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        headers = {"location": self.location} if self.location else {}
        return httpx.Response(self.status, headers=headers)


def _resolver(*answers: list[str]):  # type: ignore[no-untyped-def]
    """A resolver that gives ``answers[i]`` on the i-th lookup (the last one
    after that): DNS that changes its answer between two lookups."""
    calls: list[str] = []

    async def resolve(host: str, port: int) -> list[str]:
        calls.append(host)
        return answers[min(len(calls), len(answers)) - 1]

    resolve.calls = calls  # type: ignore[attr-defined]
    return resolve


FCM = "https://fcm.googleapis.com/fcm/send/abc"
PUBLIC = "142.250.180.10"


async def _send(sender: WebPushNotificationSender, endpoint: str = FCM) -> None:
    await sender.send(
        channel=NotificationChannelKind.webpush,
        target=_subscription(endpoint),
        title="T",
        body="B",
    )


async def test_a_push_goes_to_the_checked_address_encrypted_and_signed() -> None:
    net = Network()
    sender = WebPushNotificationSender(
        fallback=RecordingWebPush(),
        inner=net,
        resolve=_resolver([PUBLIC]),
    )
    await _send(sender)
    (req,) = net.requests
    assert req.url.host == PUBLIC
    assert req.headers["host"] == "fcm.googleapis.com"
    assert req.extensions["sni_hostname"] == "fcm.googleapis.com"
    assert req.headers["content-encoding"] == "aes128gcm"
    assert req.headers["authorization"].startswith("vapid t=")
    assert b'"title"' not in req.content  # encrypted, not the clear JSON payload


@pytest.mark.parametrize(
    "answer",
    [
        ["169.254.169.254"],
        ["127.0.0.1"],
        ["10.1.2.3"],
        ["100.64.0.1"],
        ["::1"],
        ["fe80::1"],
        ["fd00::1"],
        ["::ffff:169.254.169.254"],
        ["64:ff9b::a9fe:a9fe"],
        [PUBLIC, "169.254.169.254"],
    ],
)
async def test_a_push_service_name_that_resolves_inward_is_not_contacted(
    answer: list[str],
) -> None:
    net = Network()
    sender = WebPushNotificationSender(
        fallback=RecordingWebPush(),
        inner=net,
        resolve=_resolver(answer),
    )
    with pytest.raises(RuntimeError, match="unsafe destination"):
        await _send(sender)
    assert net.requests == []


async def test_dns_that_rebinds_between_two_sends_reaches_nothing_inward() -> None:
    """Public at the first lookup, metadata at the second: each send resolves
    once and connects to what it checked, so the second sends nothing."""
    net = Network()
    resolve = _resolver([PUBLIC], ["169.254.169.254"])
    sender = WebPushNotificationSender(fallback=RecordingWebPush(), inner=net, resolve=resolve)
    await _send(sender)
    with pytest.raises(RuntimeError, match="unsafe destination"):
        await _send(sender)
    assert [r.url.host for r in net.requests] == [PUBLIC]


async def test_a_redirect_to_the_metadata_address_is_not_followed() -> None:
    net = Network(status=307, location="http://169.254.169.254/latest/meta-data")
    sender = WebPushNotificationSender(
        fallback=RecordingWebPush(),
        inner=net,
        resolve=_resolver([PUBLIC]),
    )
    with pytest.raises(RuntimeError, match="307"):
        await _send(sender)
    assert [r.url.host for r in net.requests] == [PUBLIC]


async def test_gone_is_reported_for_pruning() -> None:
    sender = WebPushNotificationSender(
        fallback=RecordingWebPush(),
        inner=Network(status=410),
        resolve=_resolver([PUBLIC]),
    )
    with pytest.raises(WebPushGone):
        await _send(sender)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://169.254.169.254/latest",
        "https://169.254.169.254/latest",
        "https://2852039166/latest",
        "https://attacker.example/push",
        "https://fcm.googleapis.com@169.254.169.254/x",
    ],
)
async def test_a_stored_endpoint_that_is_not_a_push_service_is_never_contacted(
    endpoint: str,
) -> None:
    net = Network()
    resolve = _resolver([PUBLIC])
    sender = WebPushNotificationSender(fallback=RecordingWebPush(), inner=net, resolve=resolve)
    with pytest.raises(WebPushRefused):
        await _send(sender, endpoint)
    assert net.requests == []
    assert resolve.calls == []  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "host",
    ["2852039166", "0251.0376.0251.0376", "0xa9fea9fe", "169.254.169.254", "localhost", "[::1]"],
)
async def test_resolve_public_judges_what_a_spelling_resolves_to(host: str) -> None:
    """Decimal, octal and hex spellings are not IP literals to ``ipaddress``
    and go to the system resolver, which reads them as the address they
    spell (inet_aton); the check then sees 169.254.169.254. No network: the
    resolver answers these without a query."""
    with pytest.raises(OutboundRefused):
        await resolve_public(host.strip("[]"), 443, resolve=system_resolve)


# --- the dispatcher ------------------------------------------------------------


async def test_dispatch_prunes_a_stored_row_on_a_service_no_longer_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A device registered on a push service the deployment has since taken
    off its list: the dispatcher hands it to no sender, whichever is wired,
    and removes it. A row naming no push service at all cannot be stored:
    its key fails the database CHECK, and migration 0064 deleted the old
    ones."""
    monkeypatch.setenv("MYCELIUM_WEBPUSH_PUSH_SERVICE_HOSTS", '["fcm.googleapis.com"]')
    get_settings.cache_clear()
    async with admin_session() as s:
        r = await signup(
            s, email=f"{uuid.uuid4().hex[:10]}@example.test", password="pw-strong-123", org_name="W"
        )
    org, user = r.org_id, r.user_id
    planted = f"https://web.push.apple.com/{uuid.uuid4().hex}"
    good = f"https://fcm.googleapis.com/fcm/send/{uuid.uuid4().hex}"
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.begin() as conn:
            for ep in (planted, good):
                conn.execute(
                    sa.text("INSERT INTO push_endpoint_owners (endpoint, user_id) VALUES (:e, :u)"),
                    {"e": ep, "u": user},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO push_subscriptions"
                        " (id, org_id, user_id, endpoint, endpoint_key, p256dh, auth)"
                        " VALUES (gen_random_uuid(), :o, :u, :e, :e, 'k', 'a')"
                    ),
                    {"o": org, "u": user, "e": ep},
                )
    finally:
        engine.dispose()
    sender = RecordingWebPush()
    async with tenant_session(str(org), str(user)) as s:
        await nf.set_pref(
            s, org_id=org, actor_id=user, channel=NotificationChannelKind.webpush, enabled=True
        )
        await nf.enqueue(
            s,
            org_id=org,
            actor_id=user,
            user_id=user,
            channel=NotificationChannelKind.webpush,
            kind="reminder",
            title="T",
            body="B",
        )
        res = await nf.dispatch_pending(s, org_id=org, actor_id=user, sender=sender)
        left = (
            (
                await s.execute(
                    sa.text("SELECT endpoint FROM push_subscriptions WHERE user_id = :u"),
                    {"u": user},
                )
            )
            .scalars()
            .all()
        )
    assert sender.endpoints == [good]
    assert res.sent == 1
    assert left == [good]
