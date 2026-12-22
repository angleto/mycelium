"""Third independent check of task fcdd05c4, on 582c34aa (branch
notify-targets-r2 over 2.6 d9004f16), by a verifier that did not write it.

What the two earlier rounds did not attack: the sender as the processes wire
it (system resolver, real client) under a name that answers differently each
time, malformed and oversized registrations as HTTP answers, what is left of
a device when its account, workspace, membership or login ends, and every
kind of notification 2.6 sends reaching its person on all three channels.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import uuid
from collections.abc import Iterator

import anyio
import httpx
import pytest
import sqlalchemy as sa
from cryptography.hazmat.primitives.asymmetric import ec
from httpx import ASGITransport, AsyncClient

os.environ["MYCELIUM_TELEGRAM_BOT_TOKEN"] = "test:token"
os.environ["MYCELIUM_TELEGRAM_BOT_USERNAME"] = "mycelium_test_bot"
os.environ["MYCELIUM_TELEGRAM_WEBHOOK_SECRET"] = "wh-secret-1234"

from tests_helpers import stdio_agent, web_push_keys

from mycelium_api.main import app
from mycelium_core.config import get_settings
from mycelium_core.db import tenant_session
from mycelium_core.models.notification import NotificationChannelKind
from mycelium_core.services import decision_deadlines, person_notify, user_reports
from mycelium_core.services import memberships as mem_svc
from mycelium_core.services import notifications as nf
from mycelium_core.services.notification_sender import build_notification_sender

P256DH, AUTH = web_push_keys()
PUBLIC = "142.250.180.10"


@pytest.fixture(autouse=True)
def _vapid(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    raw = ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value
    monkeypatch.setenv("MYCELIUM_VAPID_PUBLIC_KEY", "unused-by-the-sender")
    monkeypatch.setenv(
        "MYCELIUM_VAPID_PRIVATE_KEY",
        base64.urlsafe_b64encode(raw.to_bytes(32, "big")).decode().rstrip("="),
    )
    monkeypatch.setenv("MYCELIUM_VAPID_SUBJECT", "mailto:ops@example.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _ep() -> str:
    return f"https://fcm.googleapis.com/fcm/send/{uuid.uuid4().hex}"


def _sql(sql: str, **params: object) -> list[sa.Row[tuple[object, ...]]]:
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.begin() as conn:
            res = conn.execute(sa.text(sql), params)
            return list(res.all()) if res.returns_rows else []
    finally:
        engine.dispose()


def _client() -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    )


class _Person:
    def __init__(self, body: dict[str, str], email: str) -> None:
        self.id, self.org, self.email = body["user_id"], body["workspace_id"], email
        self.token = body["token"]

    def h(self, org: str | None = None) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "X-Workspace-Id": org or self.org}


async def _signup(c: AsyncClient) -> _Person:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    r = await c.post(
        "/auth/signup", json={"email": email, "password": "pw-strong-123", "workspace_name": "R3"}
    )
    assert r.status_code in (200, 201), r.text
    return _Person(dict(r.json()), email)


async def _join(owner: _Person, member: _Person) -> None:
    async with tenant_session(owner.org, owner.id) as s:
        await mem_svc.add_member(
            s,
            org_id=uuid.UUID(owner.org),
            actor_id=uuid.UUID(owner.id),
            email=member.email,
            role="member",
        )


async def _subscribe(
    c: AsyncClient, p: _Person, ep: str, *, org: str | None = None, **keys: str
) -> httpx.Response:
    return await c.post(
        "/notifications/push/subscribe",
        headers=p.h(org),
        json={"endpoint": ep, "keys": {"p256dh": P256DH, "auth": AUTH, **keys}},
    )


async def _push_on(c: AsyncClient, p: _Person, org: str | None = None) -> None:
    r = await c.put(
        "/notifications/prefs", headers=p.h(org), json={"channel": "webpush", "enabled": True}
    )
    assert r.status_code == 200, r.text


class _Recording:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    async def send(
        self, *, channel: NotificationChannelKind, target: str, title: str, body: str
    ) -> None:
        self.sent.append((channel.value, target, title))


async def _dispatch(org: str, actor: str, sender: object) -> nf.DispatchResult:
    async with tenant_session(org, actor) as s:
        return await nf.dispatch_pending(
            s,
            org_id=uuid.UUID(org),
            actor_id=uuid.UUID(actor),
            sender=sender,  # type: ignore[arg-type]
        )


# --- malformed and oversized registrations ---------------------------------


@pytest.mark.parametrize(
    "keys",
    [
        {"p256dh": ""},
        {"auth": ""},
        {"p256dh": "A" * 257},
        {"p256dh": "A" * 200_000},
        {"auth": "é" * 22},
        {"auth": AUTH[:-2]},
        # Characters the lenient base64 decoder skips, one PostgreSQL refuses.
        {"p256dh": "\x00" + P256DH},
        {"auth": AUTH + "\x00"},
    ],
    ids=[
        "p-empty",
        "a-empty",
        "p-257",
        "p-200k",
        "a-accent",
        "a-short",
        "p-nul",
        "a-nul",
    ],
)
async def test_malformed_keys_are_a_client_error_and_store_nothing(keys: dict[str, str]) -> None:
    async with _client() as c:
        p = await _signup(c)
        body = json.dumps({"endpoint": _ep(), "keys": {"p256dh": P256DH, "auth": AUTH, **keys}})
        r = await c.post(
            "/notifications/push/subscribe",
            headers={**p.h(), "content-type": "application/json"},
            content=body,
        )
    assert _sql("SELECT 1 FROM push_subscriptions WHERE user_id = :u", u=p.id) == []
    assert r.status_code == 422, (r.status_code, r.text[:200])


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://fcm.googleapis.com/fcm/send/" + "a" * 2100,
        "https://fcm.googleapis.com/fcm/send/a\x00b",
        "http://169.254.169.254/latest/x",
        "",
        "https://",
        "https://[::ffff:169.254.169.254]/fcm/send/x",
        "https://[fd00:ec2::254]/fcm/send/x",
        "https://2852039166/fcm/send/x",
        "https://0xA9FEA9FE/fcm/send/x",
        "https://0251.0376.0251.0376/fcm/send/x",
        "https://127.1/fcm/send/x",
        "https://metadata.google.internal/fcm/send/x",
        "https://localhost/fcm/send/x",
        "https://fcm.googleapis.com@169.254.169.254/fcm/send/x",
        "https://169.254.169.254#fcm.googleapis.com/fcm/send/x",
        "https://fcm.googleapis.com.169.254.169.254.nip.io/fcm/send/x",
        "file:///etc/passwd",
        "gopher://fcm.googleapis.com/fcm/send/x",
    ],
)
async def test_no_other_address_is_registered(endpoint: str) -> None:
    async with _client() as c:
        p = await _signup(c)
        r = await c.post(
            "/notifications/push/subscribe",
            headers={**p.h(), "content-type": "application/json"},
            content=json.dumps({"endpoint": endpoint, "keys": {"p256dh": P256DH, "auth": AUTH}}),
        )
        gone = await c.post(
            "/notifications/push/unsubscribe",
            headers={**p.h(), "content-type": "application/json"},
            content=json.dumps({"endpoint": endpoint}),
        )
    assert r.status_code == 422, (r.status_code, r.text[:200])
    assert gone.status_code < 500, gone.text[:200]
    assert _sql("SELECT 1 FROM push_subscriptions WHERE user_id = :u", u=p.id) == []


async def test_a_device_whose_key_is_no_curve_point_does_not_stop_the_others() -> None:
    bad = base64.urlsafe_b64encode(b"\x04" + b"\x01" * 64).decode().rstrip("=")
    good, broken = _ep(), _ep()
    posted: list[str] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        posted.append(str(request.headers["host"]) + request.url.path)
        return httpx.Response(201)

    from mycelium_core.services.notifications_webpush import WebPushNotificationSender

    async def public(host: str, port: int) -> list[str]:
        return [PUBLIC]

    async with _client() as c:
        p = await _signup(c)
        first = await _subscribe(c, p, broken, p256dh=bad)
        assert first.status_code in (204, 422), first.text
        assert (await _subscribe(c, p, good)).status_code == 204
        await _push_on(c, p)
    async with tenant_session(p.org, p.id) as s:
        await nf.enqueue(
            s,
            org_id=uuid.UUID(p.org),
            actor_id=uuid.UUID(p.id),
            user_id=uuid.UUID(p.id),
            channel=NotificationChannelKind.webpush,
            kind="k",
            title="T",
            body="B",
        )
    sender = WebPushNotificationSender(
        fallback=_Recording(), inner=httpx.MockTransport(answer), resolve=public
    )
    res = await _dispatch(p.org, p.id, sender)
    assert res.sent == 1
    assert posted == [good.removeprefix("https://")]


# --- the sender as the processes wire it ------------------------------------


@pytest.mark.parametrize(
    "answers",
    [
        # The check sees a public address, a second lookup would see this one.
        [[PUBLIC], ["169.254.169.254"]],
        [[PUBLIC], ["127.0.0.1"]],
        [["127.0.0.1"], [PUBLIC]],
        [["::ffff:169.254.169.254"], [PUBLIC]],
        [[PUBLIC, "10.0.0.1"], [PUBLIC]],
    ],
    ids=["rebind-metadata", "rebind-loopback", "loopback", "mapped", "mixed"],
)
async def test_the_wired_sender_connects_only_to_the_address_it_checked(
    answers: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``build_notification_sender()`` with nothing injected: the lookup and
    the connection are intercepted below it, at the socket."""
    lookups: list[str] = []
    connected: list[str] = []
    real = socket.getaddrinfo

    def getaddrinfo(host: object, port: object, *a: object, **k: object) -> object:
        if host != "fcm.googleapis.com":
            return real(host, port, *a, **k)  # type: ignore[arg-type]
        found = answers[min(len(lookups), len(answers) - 1)]
        lookups.append(str(host))
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
            for ip in found
        ]

    async def connect_tcp(remote_host: str, *a: object, **k: object) -> object:
        connected.append(str(remote_host))
        raise OSError("not in a test")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(anyio, "connect_tcp", connect_tcp)
    target = json.dumps({"endpoint": _ep(), "keys": {"p256dh": P256DH, "auth": AUTH}})
    with pytest.raises(Exception):  # noqa: B017 -- which error is not the claim
        await build_notification_sender().send(
            channel=NotificationChannelKind.webpush, target=target, title="T", body="B"
        )
    assert len(lookups) == 1
    assert connected == ([PUBLIC] if answers[0] == [PUBLIC] else [])


# --- after the account, the workspace, the membership or the login ends ------


async def test_the_two_probes_of_15_december_are_refused() -> None:
    ep = _ep()
    async with _client() as c:
        a, b = await _signup(c), await _signup(c)
        await _join(a, b)
        assert (await _subscribe(c, a, "http://169.254.169.254/latest/x")).status_code == 422
        assert (await _subscribe(c, a, ep)).status_code == 204
        assert (await _subscribe(c, b, ep, org=a.org)).status_code == 409
        assert (await _subscribe(c, b, ep)).status_code == 409
    rows = _sql("SELECT user_id::text FROM push_subscriptions WHERE endpoint = :e", e=ep)
    assert [tuple(r) for r in rows] == [(a.id,)]


@pytest.mark.parametrize("end", ["membership", "deactivated"])
async def test_an_ended_person_is_not_pushed_to(end: str) -> None:
    async with _client() as c:
        a, b = await _signup(c), await _signup(c)
        await _join(a, b)
        assert (await _subscribe(c, b, _ep(), org=a.org)).status_code == 204
        await _push_on(c, b, org=a.org)
    async with tenant_session(a.org, b.id) as s:
        queued = await person_notify.tell(
            s,
            org_id=uuid.UUID(a.org),
            person_id=uuid.UUID(b.id),
            kind="session_waiting",
            title="T",
            body="B",
            dedupe_key=uuid.uuid4().hex,
        )
    assert queued >= 1
    if end == "membership":
        async with tenant_session(a.org, a.id) as s:
            await mem_svc.remove_member(
                s,
                org_id=uuid.UUID(a.org),
                actor_id=uuid.UUID(a.id),
                target_user_id=uuid.UUID(b.id),
            )
    else:
        _sql("UPDATE users SET is_active = false WHERE id = :u", u=b.id)
    rec = _Recording()
    await _dispatch(a.org, a.id, rec)
    assert rec.sent == []


# --- what 2.6 sends still arrives -------------------------------------------

KINDS = [
    decision_deadlines.NOTIFICATION_KIND_SESSION,
    user_reports.NOTIFY_KIND_NEW,
    user_reports.NOTIFY_KIND_FROM_REPORTER,
    user_reports.NOTIFY_KIND_TO_REPORTER,
    "decision",
    "coordination",
]


async def test_every_kind_reaches_its_person_on_every_channel_and_nobody_else() -> None:
    """A member (not the owner, not the dispatching actor) with the three
    channels on, told of each kind by a session acting as somebody else, as
    the worker's sweeps are."""
    ep = _ep()
    chat = uuid.uuid4().int % 10**12
    async with _client() as c:
        a, b = await _signup(c), await _signup(c)
        await _join(a, b)
        _sql(
            "INSERT INTO telegram_links (user_id, chat_id, linked_at) VALUES (:u, :c, now())",
            u=b.id,
            c=chat,
        )
        assert (await _subscribe(c, b, ep, org=a.org)).status_code == 204
        for channel in ("email", "telegram", "webpush"):
            r = await c.put(
                "/notifications/prefs",
                headers=b.h(a.org),
                json={"channel": channel, "enabled": True},
            )
            assert r.status_code == 200, r.text
        shown = (await c.get("/notifications/prefs", headers=b.h(a.org))).json()
    assert {p["channel"]: p["target"] for p in shown} == {
        "email": b.email,
        "telegram": str(chat),
        "webpush": "",
    }
    for kind in KINDS:
        async with tenant_session(a.org, a.id) as s:
            n = await person_notify.tell(
                s,
                org_id=uuid.UUID(a.org),
                person_id=uuid.UUID(b.id),
                kind=kind,
                title=kind,
                body="B",
                dedupe_key=f"{kind}:{uuid.uuid4().hex}",
            )
        assert n == 3, kind
    rec = _Recording()
    res = await _dispatch(a.org, a.id, rec)
    assert (res.failed, res.suppressed) == (0, 0)
    got: dict[str, set[tuple[str, str]]] = {}
    for channel, target, title in rec.sent:
        where = json.loads(target)["endpoint"] if channel == "webpush" else target
        got.setdefault(title, set()).add((channel, where))
    assert got == {
        kind: {("email", b.email), ("telegram", str(chat)), ("webpush", ep)} for kind in KINDS
    }


async def test_over_mcp_no_argument_names_a_person_or_a_destination() -> None:
    from mycelium_mcp.gateway import execute_tool

    async with _client() as c:
        a, b = await _signup(c), await _signup(c)
        await _join(a, b)
        async with tenant_session(a.org, b.id) as s:
            await nf.set_pref(
                s,
                org_id=uuid.UUID(a.org),
                actor_id=uuid.UUID(b.id),
                channel=NotificationChannelKind.email,
                enabled=True,
            )
        # The credential is the stdio agent's: execute_tool refuses a token or
        # an org_id written among the arguments (task 675955a7).
        await stdio_agent(a.token, a.org)
        for extra in ({"user_id": b.id}, {"target": "attacker@example.test"}):
            out = await execute_tool(
                "set_notification_pref", {"channel": "email", "enabled": False, **extra}
            )
            assert out["error"]["code"] == "invalid_arguments", out
        out = await execute_tool("set_notification_pref", {"channel": "email", "enabled": False})
        assert out == {"channel": "email", "enabled": False, "target": a.email}
        prefs = (await c.get("/notifications/prefs", headers=b.h(a.org))).json()
    assert [(p["target"], p["enabled"]) for p in prefs if p["channel"] == "email"] == [
        (b.email, True)
    ]


async def test_an_ended_login_registers_and_removes_nothing() -> None:
    ep = _ep()
    async with _client() as c:
        p = await _signup(c)
        assert (await _subscribe(c, p, ep)).status_code == 204
        assert (await c.post("/auth/logout", headers=p.h())).status_code == 204
        assert (await _subscribe(c, p, _ep())).status_code == 401
        r = await c.post("/notifications/push/unsubscribe", headers=p.h(), json={"endpoint": ep})
        assert r.status_code == 401
    rows = _sql("SELECT endpoint FROM push_subscriptions WHERE user_id = :u", u=p.id)
    # The device stays the person's after a logout, as on 2.6: a push is for
    # when the page is not open. Turning it off is the page's switch.
    assert [tuple(r) for r in rows] == [(ep,)]
