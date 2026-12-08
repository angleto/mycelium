"""A notification destination belongs to one identity: attacks, surface by
surface (task fcdd05c4).

The verification of 2026-12-06 registered, with the CLI's bare token, a web
push subscription to ``http://169.254.169.254/...`` on the person's account
(204), and the worker would then have sent every notification of the person
there. A member who knew another member's endpoint took it over, because the
upsert reassigned the row to whoever registered last. And a destination
copied onto the preference outlived the link it was copied from.

Every surface that creates or changes a destination, and the attack each
one is tried with here, from another member and from a CLI token:

| surface | what it writes | tests |
|---|---|---|
| REST ``PUT /notifications/prefs`` | the caller's switch | ``test_prefs_*`` |
| MCP ``set_notification_pref`` | the caller's switch | ``test_mcp_*`` |
| REST ``POST /notifications/push/subscribe`` | a device | ``test_push_*`` |
| REST ``POST /notifications/push/unsubscribe`` | a device removed | ``test_unsubscribe_*`` |
| web: the Notifications page | the two routes above | same tests: it has no other way |
| REST ``POST /telegram/link/request`` + bot ``/start`` | the chat | ``test_telegram_*`` |
| REST ``DELETE /telegram/link`` | the chat removed | ``test_telegram_*`` |
| e-mail | the account address, which no route changes | ``test_email_*`` |

The CLI has no command that writes a destination (``mycelium notif`` lists,
dismisses and sends to oneself); its token is the attacker here.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient

os.environ["MYCELIUM_TELEGRAM_BOT_TOKEN"] = "test:token"
os.environ["MYCELIUM_TELEGRAM_BOT_USERNAME"] = "mycelium_test_bot"
os.environ["MYCELIUM_TELEGRAM_WEBHOOK_SECRET"] = "wh-secret-1234"

from mycelium_api import route_scopes
from mycelium_api.main import app
from mycelium_core.config import get_settings
from mycelium_core.db import tenant_session
from mycelium_core.models.membership import Role
from mycelium_core.models.notification import NotificationChannelKind
from mycelium_core.services import agent_tokens as at_svc
from mycelium_core.services import memberships as mem_svc
from mycelium_core.services import notifications as nf
from mycelium_core.telegram_client import (
    TelegramSendResult,
    TelegramSetWebhookResult,
    set_telegram_api_override,
)
from mycelium_mcp.server import set_notification_pref

P256DH = "BNcRdreALRFXTkOOUHK1EtK2wtaz5Ry4YfYCA_0QTpQtUbVlUls0VJXg7A8u-Ts1XbjhazAkj7I99e8QcYP7DkM"
AUTH = "tBHItJI5svbpez7KI4CCXg"
OTHER_AUTH = "AAECAwQFBgcICQoLDA0ODw"
KEYS = {"p256dh": P256DH, "auth": AUTH}


class FakeTelegramApi:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, *, chat_id: int, text: str) -> TelegramSendResult:
        self.sent.append((chat_id, text))
        return TelegramSendResult(message_id=len(self.sent))

    async def set_webhook(self, *, url: str, secret_token: str) -> TelegramSetWebhookResult:
        return TelegramSetWebhookResult(ok=True, description="ok")

    async def get_file_path(self, *, file_id: str) -> str:
        return f"voice/{file_id}.oga"

    async def download_file(self, *, file_path: str) -> bytes:
        return b""


class RecordingSender:
    def __init__(self) -> None:
        self.sent: list[tuple[NotificationChannelKind, str]] = []

    async def send(
        self, *, channel: NotificationChannelKind, target: str, title: str, body: str
    ) -> None:
        self.sent.append((channel, target))


@pytest.fixture(autouse=True)
def _reset_settings_cache() -> Iterator[None]:
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _fake_tg() -> Iterator[FakeTelegramApi]:
    api = FakeTelegramApi()
    set_telegram_api_override(lambda: api)
    try:
        yield api
    finally:
        set_telegram_api_override(None)


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


def _ep() -> str:
    return f"https://fcm.googleapis.com/fcm/send/{uuid.uuid4().hex}"


def _h(token: str, workspace_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Workspace-Id": workspace_id}


async def _signup(c: AsyncClient, email: str | None = None) -> dict[str, str]:
    r = await c.post(
        "/auth/signup",
        json={"email": email or _email(), "password": "pw-strong-123", "workspace_name": "D"},
    )
    assert r.status_code in (200, 201), r.text
    out = dict(r.json())
    out["email"] = email or ""
    return out


async def _add(owner: dict[str, str], org: str, email: str) -> None:
    async with tenant_session(org, owner["user_id"]) as s:
        await mem_svc.add_member(
            s,
            org_id=uuid.UUID(org),
            actor_id=uuid.UUID(owner["user_id"]),
            email=email,
            role="member",
        )


async def _cli_token(who: dict[str, str], org: str) -> str:
    """What ``mycelium auth login`` stores on disk: an agent token with no
    assistant bound, readable by every process of that user."""
    async with tenant_session(org, who["user_id"]) as s:
        m = await at_svc.mint(
            s,
            org_id=uuid.UUID(org),
            actor_id=uuid.UUID(who["user_id"]),
            name="cli",
            scope="cli",
            minimum_role=Role.member,
        )
    return m.raw


async def _subs(org: str) -> list[tuple[str, uuid.UUID, str]]:
    """The workspace's subscriptions as the owner role reads them, which no
    tenant policy binds: what is stored, not what a session may see."""
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                sa.text(
                    "SELECT endpoint, user_id, auth FROM push_subscriptions "
                    "WHERE org_id = :o ORDER BY created_at"
                ),
                {"o": org},
            ).all()
    finally:
        engine.dispose()
    return [(r[0], r[1], r[2]) for r in rows]


async def _team(c: AsyncClient) -> tuple[dict[str, str], dict[str, str], str]:
    a_email, b_email = _email(), _email()
    a = await _signup(c, a_email)
    b = await _signup(c, b_email)
    org = a["workspace_id"]
    await _add(a, org, b_email)
    return a, b, org


# --- web push: who registers --------------------------------------------------


async def test_push_subscribe_by_a_cli_token_is_refused() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
        org = a["workspace_id"]
        cli = await _cli_token(a, org)
        r = await c.post(
            "/notifications/push/subscribe",
            headers=_h(cli, org),
            json={"endpoint": _ep(), "keys": KEYS},
        )
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "agent.person_only"
    assert await _subs(org) == []


def test_push_routes_are_reserved_to_a_person() -> None:
    for method, path in (
        ("POST", "/notifications/push/subscribe"),
        ("POST", "/notifications/push/unsubscribe"),
    ):
        assert route_scopes.required_scope(method, path) is route_scopes.HUMAN_ONLY


async def test_push_subscribe_from_an_agent_session_is_refused_by_the_service() -> None:
    """The service asks too, whatever route reaches it: an agent session."""
    from mycelium_core.errors import ForbiddenError
    from mycelium_core.services import push_subscriptions as push_svc

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
    org, user = uuid.UUID(a["workspace_id"]), uuid.UUID(a["user_id"])
    async with tenant_session(
        str(org), str(user), actor_kind="mcp_token", actor_subject_id=str(uuid.uuid4())
    ) as s:
        with pytest.raises(ForbiddenError):
            await push_svc.upsert_subscription(
                s, org_id=org, actor_id=user, endpoint=_ep(), p256dh=P256DH, auth=AUTH
            )
    assert await _subs(str(org)) == []


# --- web push: where it may point --------------------------------------------

SSRF_ENDPOINTS = (
    "http://169.254.169.254/latest/meta-data",
    "https://169.254.169.254/latest/meta-data",
    "https://2852039166/latest",  # 169.254.169.254, decimal
    "https://0251.0376.0251.0376/latest",  # 169.254.169.254, octal
    "https://0xa9fea9fe/latest",  # 169.254.169.254, hex
    "https://[::ffff:169.254.169.254]/latest",
    "https://[::1]/x",
    "https://[fd00::1]/x",
    "https://[fe80::1]/x",
    "https://127.0.0.1/x",
    "https://localhost/x",
    "https://10.0.0.1/x",
    "https://fcm.googleapis.com@169.254.169.254/x",
    "https://169.254.169.254#@fcm.googleapis.com/x",
    "https://fcm.googleapis.com:8443/fcm/send/x",
    "https://fcm.googleapis.com./fcm/send/x",
    "https://fcm.googleapis.com.attacker.example/x",
    "https://attacker.example/push",
    "https://notify.windows.com/x",
    "ftp://fcm.googleapis.com/x",
    "https://fcm.googleapis.com\\@169.254.169.254/x",
)


async def test_push_subscribe_refuses_every_endpoint_that_is_not_a_push_service() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
        org = a["workspace_id"]
        h = _h(a["token"], org)
        refused = {}
        for endpoint in SSRF_ENDPOINTS:
            r = await c.post(
                "/notifications/push/subscribe",
                headers=h,
                json={"endpoint": endpoint, "keys": KEYS},
            )
            refused[endpoint] = (r.status_code, r.json().get("code"))
        ok = await c.post(
            "/notifications/push/subscribe", headers=h, json={"endpoint": _ep(), "keys": KEYS}
        )
    assert all(v == (422, "notification.push_subscription_invalid") for v in refused.values()), (
        refused
    )
    assert ok.status_code == 204, ok.text
    assert len(await _subs(org)) == 1


async def test_push_subscribe_refuses_malformed_keys_and_extra_fields() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a, b, org = await _team(c)
        h = _h(b["token"], org)
        bad_keys = await c.post(
            "/notifications/push/subscribe",
            headers=h,
            json={"endpoint": _ep(), "keys": {"p256dh": "k", "auth": "a"}},
        )
        naming_someone = await c.post(
            "/notifications/push/subscribe",
            headers=h,
            json={"endpoint": _ep(), "keys": KEYS, "user_id": a["user_id"]},
        )
        browser_shape = await c.post(
            "/notifications/push/subscribe",
            headers=h,
            json={"endpoint": _ep(), "keys": KEYS, "expirationTime": None},
        )
    assert bad_keys.status_code == 422, bad_keys.text
    assert naming_someone.status_code == 422, naming_someone.text
    assert browser_shape.status_code == 204, browser_shape.text
    assert {u for _, u, _ in await _subs(org)} == {uuid.UUID(b["user_id"])}


# --- web push: whose it is ----------------------------------------------------


async def test_registrations_of_one_device_meet_on_its_lock_and_all_succeed() -> None:
    """Several tabs of one browser register at the same moment. Without a
    meeting point, two of them could both pass the owner insert's conflict
    pre-check and meet in the index, an interleaving no test can force and
    that answered 409 once in about eight runs. Registration therefore holds
    the device's lock until it commits. Here the test holds that lock
    itself, waits until all four registrations are queued behind it, and
    lets them go: every one is the same person's device, never a 409, one
    row, one owner."""
    import asyncio

    from mycelium_core.push_endpoints import canonical_endpoint
    from mycelium_core.services import push_subscriptions as push_svc

    ep = _ep()
    lock = sa.text("SELECT pg_advisory_lock(hashtextextended(:k, 0))")
    unlock = sa.text("SELECT pg_advisory_unlock(hashtextextended(:k, 0))")
    name = {"k": push_svc._LOCK_NAMESPACE + canonical_endpoint(ep)}
    waiting = sa.text(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE wait_event_type = 'Lock' AND wait_event = 'advisory'"
        " AND query LIKE '%pg_advisory_xact_lock%'"
    )
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            a = await _signup(c)
            org = a["workspace_id"]
            with engine.connect() as holder, engine.connect() as watcher:
                holder.execute(lock, name)
                holder.commit()
                tabs = [
                    asyncio.ensure_future(
                        c.post(
                            "/notifications/push/subscribe",
                            headers=_h(a["token"], org),
                            json={"endpoint": ep, "keys": KEYS},
                        )
                    )
                    for _ in range(4)
                ]
                queued = 0
                for _ in range(400):
                    await asyncio.sleep(0.025)
                    queued = watcher.execute(waiting).scalar_one()
                    watcher.commit()
                    if queued == 4 or any(t.done() for t in tabs):
                        break
                done_early = [t for t in tabs if t.done()]
                holder.execute(unlock, name)
                holder.commit()
                replies = await asyncio.gather(*tabs)
    finally:
        engine.dispose()
    assert done_early == [], "a registration went past a device lock held by another session"
    assert queued == 4
    assert [r.status_code for r in replies] == [204] * 4, [r.text for r in replies]
    assert await _subs(org) == [(ep, uuid.UUID(a["user_id"]), AUTH)]


async def test_a_member_cannot_take_another_members_endpoint() -> None:
    ep = _ep()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a, b, org = await _team(c)
        assert (
            await c.post(
                "/notifications/push/subscribe",
                headers=_h(a["token"], org),
                json={"endpoint": ep, "keys": KEYS},
            )
        ).status_code == 204
        r = await c.post(
            "/notifications/push/subscribe",
            headers=_h(b["token"], org),
            json={"endpoint": ep, "keys": {"p256dh": P256DH, "auth": OTHER_AUTH}},
        )
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "notification.push_endpoint_taken"
    # Still A's, with A's keys.
    assert await _subs(org) == [(ep, uuid.UUID(a["user_id"]), AUTH)]


# Spellings of one device: the client sends each to the same resource, or
# RFC 3986 makes it equivalent, or (last three) it has no single reading and
# is refused. Whatever B writes, A's device stays A's alone.
def _spellings(ep: str) -> tuple[str, ...]:
    head, token = ep.rsplit("/", 1)
    return (
        ep.replace("https://fcm.", "HTTPS://FCM."),
        ep.replace(".com/", ".com:443/"),
        ep.replace(".com/", ".com:/"),
        ep + "?",
        ep + "#",
        f"{head}/%{ord(token[0]):02x}{token[1:]}",
        ep.replace("/send/", "/%73end/"),
        ep.replace("/send/", "/send//"),
        ep.replace("/send/", "/x/../send/"),
        ep.replace("fcm.", "ｆcm."),  # noqa: RUF001 -- the fullwidth f is the attack
    )


async def test_no_spelling_of_another_members_endpoint_is_registered() -> None:
    ep = _ep()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a, b, org = await _team(c)
        first = await c.post(
            "/notifications/push/subscribe",
            headers=_h(a["token"], org),
            json={"endpoint": ep.replace("https://fcm.", "HTTPS://FCM."), "keys": KEYS},
        )
        verdicts = {}
        for spelling in _spellings(ep):
            r = await c.post(
                "/notifications/push/subscribe",
                headers=_h(b["token"], org),
                json={"endpoint": spelling, "keys": {"p256dh": P256DH, "auth": OTHER_AUTH}},
            )
            verdicts[spelling] = r.status_code
        # A's own other spelling refreshes A's one row, which keeps the URL
        # it was registered with.
        again = await c.post(
            "/notifications/push/subscribe",
            headers=_h(a["token"], org),
            json={"endpoint": ep.replace(".com/", ".com:443/"), "keys": KEYS},
        )
    assert first.status_code == 204, first.text
    assert again.status_code == 204, again.text
    assert all(v in (409, 422) for v in verdicts.values()), verdicts
    assert [v for v in verdicts.values() if v == 409], verdicts
    # Stored once, as A's, with the URL A's browser wrote.
    assert await _subs(org) == [
        (ep.replace("https://fcm.", "HTTPS://FCM."), uuid.UUID(a["user_id"]), AUTH)
    ]


async def test_the_url_sent_is_the_one_registered_byte_for_byte(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The key is for whose device it is, never for the send: a push service
    may compare its URLs byte for byte, so a WNS endpoint registered with
    lower-case percent-encoding is sent with it, while the same device spelt
    in upper case by another person is that device, and is refused."""
    import base64

    import httpx
    from cryptography.hazmat.primitives.asymmetric import ec

    from mycelium_core.services.notifications_webpush import WebPushNotificationSender

    key = ec.generate_private_key(ec.SECP256R1())
    raw_key = key.private_numbers().private_value.to_bytes(32, "big")
    monkeypatch.setenv("MYCELIUM_VAPID_PUBLIC_KEY", "unused-by-the-sender")
    monkeypatch.setenv(
        "MYCELIUM_VAPID_PRIVATE_KEY", base64.urlsafe_b64encode(raw_key).decode().rstrip("=")
    )
    monkeypatch.setenv("MYCELIUM_VAPID_SUBJECT", "mailto:ops@example.test")
    get_settings.cache_clear()

    token = uuid.uuid4().hex
    ep = f"https://wns2-par02p.notify.windows.com/w/?token=BQYAAAB%2bab%2f{token}%3d"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a, b, org = await _team(c)
        mine = await c.post(
            "/notifications/push/subscribe",
            headers=_h(a["token"], org),
            json={"endpoint": ep, "keys": KEYS},
        )
        theirs = await c.post(
            "/notifications/push/subscribe",
            headers=_h(b["token"], org),
            json={
                "endpoint": ep.replace("%2b", "%2B").replace("%2f", "%2F"),
                "keys": {"p256dh": P256DH, "auth": OTHER_AUTH},
            },
        )
    assert mine.status_code == 204, mine.text
    assert theirs.status_code == 409, theirs.text
    assert await _subs(org) == [(ep, uuid.UUID(a["user_id"]), AUTH)]

    class Net(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.urls: list[bytes] = []

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            self.urls.append(request.url.raw_path)
            return httpx.Response(201)

    async def public(host: str, port: int) -> list[str]:
        return ["142.250.180.10"]

    net = Net()
    sender = WebPushNotificationSender(fallback=RecordingSender(), inner=net, resolve=public)
    async with tenant_session(org, a["user_id"], actor_kind="human_api") as s:
        await nf.set_pref(
            s,
            org_id=uuid.UUID(org),
            actor_id=uuid.UUID(a["user_id"]),
            channel=NotificationChannelKind.webpush,
            enabled=True,
        )
        await nf.enqueue(
            s,
            org_id=uuid.UUID(org),
            actor_id=uuid.UUID(a["user_id"]),
            user_id=uuid.UUID(a["user_id"]),
            channel=NotificationChannelKind.webpush,
            kind="reminder",
            title="T",
            body="B",
        )
        res = await nf.dispatch_pending(
            s, org_id=uuid.UUID(org), actor_id=uuid.UUID(a["user_id"]), sender=sender
        )
    assert res.sent == 1, res
    assert net.urls == [ep.split("windows.com", 1)[1].encode()]


async def test_a_device_is_removed_by_any_spelling_of_it() -> None:
    """Found by key, and its owner row goes with it: the release trigger
    keys on the key, not on the URL as written."""
    ep = _ep()
    written = ep.replace("https://fcm.", "HTTPS://FCM.").replace(".com/", ".com:443/")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
        org = a["workspace_id"]
        await c.post(
            "/notifications/push/subscribe",
            headers=_h(a["token"], org),
            json={"endpoint": written, "keys": KEYS},
        )
        r = await c.post(
            "/notifications/push/unsubscribe",
            headers=_h(a["token"], org),
            json={"endpoint": ep + "?"},
        )
    assert r.status_code == 204, r.text
    assert await _subs(org) == []
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.connect() as conn:
            owners = conn.execute(
                sa.text("SELECT count(*) FROM push_endpoint_owners WHERE endpoint = :e"), {"e": ep}
            ).scalar_one()
    finally:
        engine.dispose()
    assert owners == 0


async def test_an_integrity_failure_other_than_the_owner_is_not_reported_as_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the foreign key to the endpoint's owner means "another person's
    device". Here the database CHECK fails (a spelling that is not the
    canonical one reaches it): that is a fault of ours, raised as one, never
    a 409 that sends the browser to subscribe again."""
    from sqlalchemy.exc import IntegrityError

    from mycelium_core.services import push_subscriptions as push_svc

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
    org, user = uuid.UUID(a["workspace_id"]), uuid.UUID(a["user_id"])
    # The key handed to the database is the URL itself, not its one spelling.
    monkeypatch.setattr(push_svc, "_registrable", lambda endpoint: endpoint)
    with pytest.raises(IntegrityError, match="ck_push_subscriptions_endpoint_key_canonical"):
        async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
            await push_svc.upsert_subscription(
                s,
                org_id=org,
                actor_id=user,
                endpoint=_ep().replace(".com/", ".com:443/"),
                p256dh=P256DH,
                auth=AUTH,
            )
    assert await _subs(str(org)) == []


async def test_an_endpoint_is_one_persons_across_workspaces() -> None:
    """A row of another workspace is invisible to this one; the database
    still refuses the second person (the owner table's foreign key)."""
    ep = _ep()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
        b = await _signup(c)
        assert (
            await c.post(
                "/notifications/push/subscribe",
                headers=_h(a["token"], a["workspace_id"]),
                json={"endpoint": ep, "keys": KEYS},
            )
        ).status_code == 204
        r = await c.post(
            "/notifications/push/subscribe",
            headers=_h(b["token"], b["workspace_id"]),
            json={"endpoint": ep, "keys": KEYS},
        )
        # The same person in a second workspace of theirs is the same device.
        a2 = await c.post(
            "/workspaces", headers={"Authorization": f"Bearer {a['token']}"}, json={"name": "A2"}
        )
    assert r.status_code == 409, r.text
    assert await _subs(b["workspace_id"]) == []
    assert a2.status_code in (200, 201), a2.text
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        again = await c.post(
            "/notifications/push/subscribe",
            headers=_h(a["token"], a2.json()["id"]),
            json={"endpoint": ep, "keys": KEYS},
        )
    assert again.status_code == 204, again.text


async def test_unsubscribe_cannot_remove_another_members_device_nor_by_token() -> None:
    ep = _ep()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a, b, org = await _team(c)
        await c.post(
            "/notifications/push/subscribe",
            headers=_h(a["token"], org),
            json={"endpoint": ep, "keys": KEYS},
        )
        by_member = await c.post(
            "/notifications/push/unsubscribe", headers=_h(b["token"], org), json={"endpoint": ep}
        )
        by_cli = await c.post(
            "/notifications/push/unsubscribe",
            headers=_h(await _cli_token(a, org), org),
            json={"endpoint": ep},
        )
    assert by_member.status_code == 204  # nothing of B's to remove
    assert by_cli.status_code == 403, by_cli.text
    assert await _subs(org) == [(ep, uuid.UUID(a["user_id"]), AUTH)]


async def test_the_database_refuses_a_change_of_owner_or_of_endpoint() -> None:
    """By privilege, whatever the session says: the application may update a
    subscription's keys and a preference's switch, nothing else."""
    from sqlalchemy.exc import DBAPIError

    ep = _ep()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a, b, org = await _team(c)
        await c.post(
            "/notifications/push/subscribe",
            headers=_h(a["token"], org),
            json={"endpoint": ep, "keys": KEYS},
        )
    for statement in (
        "UPDATE push_subscriptions SET user_id = :b",
        "UPDATE push_subscriptions SET endpoint = 'https://fcm.googleapis.com/x'",
        "UPDATE notification_prefs SET user_id = :b",
        "UPDATE push_endpoint_owners SET user_id = :b",
    ):
        with pytest.raises(DBAPIError, match="permission denied"):
            async with tenant_session(org, a["user_id"], actor_kind="human_api") as s:
                await s.execute(sa.text(statement), {"b": b["user_id"]})


# --- whom a notification reaches ----------------------------------------------


async def test_a_removed_member_is_not_notified() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a, b, org = await _team(c)
    org_id, a_id, b_id = uuid.UUID(org), uuid.UUID(a["user_id"]), uuid.UUID(b["user_id"])
    async with tenant_session(org, a["user_id"]) as s:
        await nf.enqueue(
            s,
            org_id=org_id,
            actor_id=a_id,
            user_id=b_id,
            channel=NotificationChannelKind.email,
            kind="reminder",
            title="T",
            body="B",
        )
        await mem_svc.remove_member(s, org_id=org_id, actor_id=a_id, target_user_id=b_id)
    sender = RecordingSender()
    async with tenant_session(org, a["user_id"]) as s:
        res = await nf.dispatch_pending(s, org_id=org_id, actor_id=a_id, sender=sender)
    assert sender.sent == []
    assert res.suppressed == 1


def _set_account_email(user_id: str, email: str) -> None:
    """What an operator, or a future change-of-address flow, does to the
    account: the address changes after the preference was switched on."""
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text("UPDATE users SET email = :e WHERE id = :u"), {"e": email, "u": user_id}
            )
    finally:
        engine.dispose()


async def test_email_goes_to_the_account_address_and_no_route_changes_it() -> None:
    email = _email()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c, email)
        org = a["workspace_id"]
        r = await c.patch(
            "/auth/me", headers=_h(a["token"], org), json={"email": "attacker@example.test"}
        )
        me = await c.get("/auth/me", headers=_h(a["token"], org))
    assert me.json()["email"] == email, r.text


async def test_email_is_read_from_the_account_when_sent_not_when_switched_on() -> None:
    """The destination is the account's address at the moment of sending. A
    copy taken when the switch was flipped would keep reaching an address
    the person no longer proves."""
    before, after = _email(), _email()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c, before)
        org = a["workspace_id"]
        on = await c.put(
            "/notifications/prefs",
            headers=_h(a["token"], org),
            json={"channel": "email", "enabled": True},
        )
        assert on.status_code == 200, on.text
        _set_account_email(a["user_id"], after)
        prefs = (await c.get("/notifications/prefs", headers=_h(a["token"], org))).json()
    assert next(p for p in prefs if p["channel"] == "email")["target"] == after
    sender = RecordingSender()
    async with tenant_session(org, a["user_id"]) as s:
        await nf.notify_self(
            s, org_id=uuid.UUID(org), actor_id=uuid.UUID(a["user_id"]), title="T", body="B"
        )
        await nf.dispatch_pending(
            s, org_id=uuid.UUID(org), actor_id=uuid.UUID(a["user_id"]), sender=sender
        )
    assert sender.sent == [(NotificationChannelKind.email, after)]


# --- preferences: other member, CLI token ------------------------------------


async def test_prefs_from_a_cli_token_write_only_the_callers_own_switch() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a, b, org = await _team(c)
        cli_b = await _cli_token(b, org)
        r = await c.put(
            "/notifications/prefs",
            headers=_h(cli_b, org),
            json={"channel": "email", "enabled": False, "user_id": a["user_id"]},
        )
        ok = await c.put(
            "/notifications/prefs",
            headers=_h(cli_b, org),
            json={"channel": "email", "enabled": True},
        )
        a_prefs = (await c.get("/notifications/prefs", headers=_h(a["token"], org))).json()
    assert r.status_code == 422, r.text
    assert ok.status_code == 200 and ok.json()["user_id"] == b["user_id"]
    a_email = next(p for p in a_prefs if p["channel"] == "email")
    assert a_email["enabled"] is True


async def test_mcp_pref_reaches_only_the_callers_proved_address() -> None:
    # The stdio tool takes a person's session token only (an agent token is
    # refused there and connects over HTTP, where the same service runs).
    b_email = _email()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
        b = await _signup(c, b_email)
        org = a["workspace_id"]
        await _add(a, org, b_email)
    out = await set_notification_pref(token=b["token"], org_id=org, channel="email", enabled=True)
    assert out == {"channel": "email", "enabled": True, "target": b_email}


# --- Telegram: link and relink -----------------------------------------------


async def _link(c: AsyncClient, who: dict[str, str], org: str, chat_id: int) -> None:
    issued = await c.post("/telegram/link/request", headers=_h(who["token"], org))
    assert issued.status_code == 200, issued.text
    wh = await c.post(
        "/telegram/webhook/wh-secret-1234",
        json={
            "update_id": uuid.uuid4().int & ((1 << 62) - 1),
            "message": {
                "chat": {"id": chat_id, "type": "private", "username": "u"},
                "text": f"/start {issued.json()['code']}",
            },
        },
    )
    assert wh.status_code == 200, wh.text


async def test_telegram_link_cannot_be_minted_or_removed_by_a_cli_token() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
        org = a["workspace_id"]
        cli = await _cli_token(a, org)
        mint = await c.post("/telegram/link/request", headers=_h(cli, org))
        unlink = await c.delete("/telegram/link", headers=_h(cli, org))
    assert mint.status_code == 403, mint.text
    assert unlink.status_code == 403, unlink.text


async def test_telegram_link_minting_from_an_agent_session_is_refused_by_the_service() -> None:
    from mycelium_core.errors import ForbiddenError
    from mycelium_core.services import telegram_link as tl

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
    async with tenant_session(
        a["workspace_id"], a["user_id"], actor_kind="mcp_token", actor_subject_id=str(uuid.uuid4())
    ) as s:
        with pytest.raises(ForbiddenError):
            await tl.create_link_code(
                s,
                org_id=uuid.UUID(a["workspace_id"]),
                user_id=uuid.UUID(a["user_id"]),
                bot_username="mycelium_test_bot",
            )


async def test_telegram_after_a_relink_the_old_chat_is_nobodys_destination() -> None:
    """A is linked to a chat and has Telegram on in two workspaces. A
    unlinks from the first; the chat is then linked by B. A notification for
    A in the SECOND workspace, whose preference nobody rewrote, must not
    reach the chat that is now B's. With the destination copied on the
    preference it did: the copy still held the chat."""
    chat = uuid.uuid4().int & 0xFFFFFFFF
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
        b = await _signup(c)
        org1 = a["workspace_id"]
        w2 = await c.post(
            "/workspaces", headers={"Authorization": f"Bearer {a['token']}"}, json={"name": "W2"}
        )
        assert w2.status_code in (200, 201), w2.text
        org2 = w2.json()["id"]
        await _link(c, a, org1, chat)
        on2 = await c.put(
            "/notifications/prefs",
            headers=_h(a["token"], org2),
            json={"channel": "telegram", "enabled": True},
        )
        assert on2.status_code == 200 and on2.json()["target"] == str(chat), on2.text
        assert (await c.delete("/telegram/link", headers=_h(a["token"], org1))).status_code == 204
        await _link(c, b, b["workspace_id"], chat)
        a2 = await c.get("/notifications/prefs", headers=_h(a["token"], org2))
    tg = next(p for p in a2.json() if p["channel"] == "telegram")
    assert tg["target"] == ""
    sender = RecordingSender()
    async with tenant_session(org2, a["user_id"]) as s:
        await nf.enqueue(
            s,
            org_id=uuid.UUID(org2),
            actor_id=uuid.UUID(a["user_id"]),
            user_id=uuid.UUID(a["user_id"]),
            channel=NotificationChannelKind.telegram,
            kind="reminder",
            title="for A only",
            body="B",
        )
        res = await nf.dispatch_pending(
            s, org_id=uuid.UUID(org2), actor_id=uuid.UUID(a["user_id"]), sender=sender
        )
    assert sender.sent == []
    assert res.failed == 1


async def test_the_linked_chat_is_read_only_for_a_member_of_the_workspace() -> None:
    """The worker reads a recipient's chat through a definer function, since
    the link row is visible to its own person only. The function answers
    only for a member of the session's workspace, so a session of another
    workspace cannot read where a stranger is reached."""
    chat = uuid.uuid4().int & 0xFFFFFFFF
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
        stranger = await _signup(c)
        await _link(c, a, a["workspace_id"], chat)
    tg = NotificationChannelKind.telegram
    async with tenant_session(a["workspace_id"], a["user_id"]) as s:
        own = await nf.proved_destination(s, user_id=uuid.UUID(a["user_id"]), channel=tg)
    async with tenant_session(stranger["workspace_id"], stranger["user_id"]) as s:
        other = await nf.proved_destination(s, user_id=uuid.UUID(a["user_id"]), channel=tg)
    assert own == str(chat)
    assert other is None


# --- no owner row outlives its last device --------------------------------------


async def _owner_of(endpoint: str) -> uuid.UUID | None:
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.connect() as conn:
            owner: uuid.UUID | None = conn.execute(
                sa.text("SELECT user_id FROM push_endpoint_owners WHERE endpoint = :e"),
                {"e": endpoint},
            ).scalar_one_or_none()
            return owner
    finally:
        engine.dispose()


class GoneSender:
    async def send(
        self, *, channel: NotificationChannelKind, target: str, title: str, body: str
    ) -> None:
        from mycelium_core.services.notifications_webpush import WebPushGone

        raise WebPushGone("410")


async def test_a_pruned_endpoint_leaves_no_owner_row_whoever_prunes_it() -> None:
    """The worker's session is not the recipient's, and the owner table shows
    a session its own person's rows only: the release happens in the
    database, in the statement that deletes the device."""
    ep = _ep()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a, b, org = await _team(c)
        h = _h(b["token"], org)
        sub = await c.post(
            "/notifications/push/subscribe", headers=h, json={"endpoint": ep, "keys": KEYS}
        )
        assert sub.status_code == 204, sub.text
        on = await c.put(
            "/notifications/prefs", headers=h, json={"channel": "webpush", "enabled": True}
        )
        assert on.status_code == 200, on.text
    assert await _owner_of(ep) == uuid.UUID(b["user_id"])
    async with tenant_session(org, a["user_id"]) as s:  # A's session, B's device
        await nf.enqueue(
            s,
            org_id=uuid.UUID(org),
            actor_id=uuid.UUID(a["user_id"]),
            user_id=uuid.UUID(b["user_id"]),
            channel=NotificationChannelKind.webpush,
            kind="reminder",
            title="T",
            body="B",
        )
        await nf.dispatch_pending(
            s, org_id=uuid.UUID(org), actor_id=uuid.UUID(a["user_id"]), sender=GoneSender()
        )
    assert await _subs(org) == []
    assert await _owner_of(ep) is None


async def test_an_owner_row_stays_while_another_workspace_holds_the_device() -> None:
    ep = _ep()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
        org1 = a["workspace_id"]
        w2 = await c.post(
            "/workspaces", headers={"Authorization": f"Bearer {a['token']}"}, json={"name": "W2"}
        )
        org2 = w2.json()["id"]
        for org in (org1, org2):
            r = await c.post(
                "/notifications/push/subscribe",
                headers=_h(a["token"], org),
                json={"endpoint": ep, "keys": KEYS},
            )
            assert r.status_code == 204, r.text
        gone1 = await c.post(
            "/notifications/push/unsubscribe", headers=_h(a["token"], org1), json={"endpoint": ep}
        )
        assert gone1.status_code == 204
        assert await _owner_of(ep) == uuid.UUID(a["user_id"])
        gone2 = await c.post(
            "/notifications/push/unsubscribe", headers=_h(a["token"], org2), json={"endpoint": ep}
        )
        assert gone2.status_code == 204
    assert await _owner_of(ep) is None
