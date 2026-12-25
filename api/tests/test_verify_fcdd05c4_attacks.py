"""Adversarial verification of task fcdd05c4 (branch notify-targets-2.6,
commit 1bb4dd4f), written by a verifier that did not write the delivery.

Each test attacks one claim of the delivery. The verdict observed on
1bb4dd4f is recorded in the docstring of each test (RED: the claim does not
hold; GREEN: the attack was refused).
"""

from __future__ import annotations

import asyncio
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
from httpx import ASGITransport, AsyncClient

os.environ["MYCELIUM_TELEGRAM_BOT_TOKEN"] = "test:token"
os.environ["MYCELIUM_TELEGRAM_BOT_USERNAME"] = "mycelium_test_bot"
os.environ["MYCELIUM_TELEGRAM_WEBHOOK_SECRET"] = "wh-secret-1234"

from tests_helpers import web_push_keys

from mycelium_api.main import app
from mycelium_core.config import get_settings
from mycelium_core.db import tenant_session
from mycelium_core.errors import ForbiddenError
from mycelium_core.models.notification import NotificationChannelKind
from mycelium_core.outbound_http import OutboundRefused, PublicOnlyTransport
from mycelium_core.push_endpoints import DEFAULT_PUSH_SERVICE_HOSTS, endpoint_refusal
from mycelium_core.services import memberships as mem_svc
from mycelium_core.services import notifications as nf
from mycelium_core.services import push_subscriptions as push_svc
from mycelium_core.services import telegram_link as tl_svc
from mycelium_core.services.notifications_webpush import WebPushNotificationSender
from mycelium_core.telegram_client import (
    TelegramSendResult,
    TelegramSetWebhookResult,
    set_telegram_api_override,
)

P256DH, AUTH = web_push_keys()
_, OTHER_AUTH = web_push_keys()
KEYS = {"p256dh": P256DH, "auth": AUTH}
PUBLIC = "142.250.180.10"


class _FakeTelegramApi:
    async def send_message(self, *, chat_id: int, text: str) -> TelegramSendResult:
        return TelegramSendResult(message_id=1)

    async def set_webhook(self, *, url: str, secret_token: str) -> TelegramSetWebhookResult:
        return TelegramSetWebhookResult(ok=True, description="ok")

    async def get_file_path(self, *, file_id: str) -> str:
        return f"voice/{file_id}.oga"

    async def download_file(self, *, file_path: str) -> bytes:
        return b""


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    key = ec.generate_private_key(ec.SECP256R1())
    raw = key.private_numbers().private_value.to_bytes(32, "big")
    monkeypatch.setenv("MYCELIUM_VAPID_PUBLIC_KEY", "unused-by-the-sender")
    monkeypatch.setenv(
        "MYCELIUM_VAPID_PRIVATE_KEY", base64.urlsafe_b64encode(raw).decode().rstrip("=")
    )
    monkeypatch.setenv("MYCELIUM_VAPID_SUBJECT", "mailto:ops@example.test")
    get_settings.cache_clear()
    set_telegram_api_override(lambda: _FakeTelegramApi())
    try:
        yield
    finally:
        set_telegram_api_override(None)
        get_settings.cache_clear()


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


def _ep() -> str:
    return f"https://fcm.googleapis.com/fcm/send/{uuid.uuid4().hex}"


def _h(token: str, workspace_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Workspace-Id": workspace_id}


async def _signup(c: AsyncClient, email: str | None = None) -> dict[str, str]:
    r = await c.post(
        "/auth/signup",
        json={"email": email or _email(), "password": "pw-strong-123", "workspace_name": "V"},
    )
    assert r.status_code in (200, 201), r.text
    return dict(r.json())


async def _team(c: AsyncClient) -> tuple[dict[str, str], dict[str, str], str]:
    b_email = _email()
    a = await _signup(c)
    b = await _signup(c, b_email)
    org = a["workspace_id"]
    async with tenant_session(org, a["user_id"]) as s:
        await mem_svc.add_member(
            s,
            org_id=uuid.UUID(org),
            actor_id=uuid.UUID(a["user_id"]),
            email=b_email,
            role="member",
        )
    return a, b, org


def _owner_sql(sql: str, **params: object) -> list[sa.Row[object]]:
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.begin() as conn:
            res = conn.execute(sa.text(sql), params)
            return list(res.all()) if res.returns_rows else []
    finally:
        engine.dispose()


async def _subscribe(
    c: AsyncClient, who: dict[str, str], org: str, endpoint: str, auth: str = AUTH
) -> httpx.Response:
    return await c.post(
        "/notifications/push/subscribe",
        headers=_h(who["token"], org),
        json={"endpoint": endpoint, "keys": {"p256dh": P256DH, "auth": auth}},
    )


# --- d. one owner per endpoint: spellings of the same push resource ----------

# Each spelling is the same resource at the same push service: the host is
# case-insensitive (RFC 3986 3.2.2), 443 is https's default port, and an empty
# query/port is the same URL. The owner key is the raw string.
ALIASES = (
    lambda ep: ep.replace("fcm.googleapis.com", "FCM.googleapis.com"),
    lambda ep: ep.replace("fcm.googleapis.com", "fcm.googleapis.com:443"),
    lambda ep: ep.replace("fcm.googleapis.com", "fcm.googleapis.com:"),
    lambda ep: ep + "?",
)


@pytest.mark.parametrize("alias", ALIASES, ids=["upper-host", "port-443", "empty-port", "empty-q"])
async def test_d_a_spelling_of_another_members_endpoint_is_refused(alias) -> None:  # type: ignore[no-untyped-def]
    """Claim: an endpoint has one owner across all workspaces. Attack: B
    registers A's device endpoint written differently. Observed on 1bb4dd4f:
    RED, 204 for every spelling, and B owns a second owner row for A's
    device."""
    ep = _ep()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a, b, org = await _team(c)
        assert (await _subscribe(c, a, org, ep)).status_code == 204
        r = await _subscribe(c, b, org, alias(ep), auth=OTHER_AUTH)
    # The URL httpx sends to is the same resource.
    assert httpx.URL(alias(ep)).host == httpx.URL(ep).host
    assert r.status_code == 409, (r.status_code, r.text)
    owners = _owner_sql(
        "SELECT DISTINCT user_id FROM push_subscriptions WHERE lower(endpoint) LIKE :p",
        p="%" + ep.rsplit("/", 1)[1] + "%",
    )
    assert {o[0] for o in owners} == {uuid.UUID(a["user_id"])}


async def test_d_uppercase_scheme_is_not_reported_as_someone_elses_endpoint() -> None:
    """``HTTPS://`` passes the service check (urlsplit lowercases the scheme)
    and fails the database CHECK ``LIKE 'https://%'``; the IntegrityError is
    then reported as "endpoint taken". Observed on 1bb4dd4f: RED, 409
    notification.push_endpoint_taken for an endpoint nobody holds."""
    ep = _ep().replace("https://", "HTTPS://")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
        r = await _subscribe(c, a, a["workspace_id"], ep)
    assert r.status_code in (204, 422), (r.status_code, r.text)


async def test_d_concurrent_registration_by_two_identities_yields_one_owner() -> None:
    """Race: A in its workspace and B in its own register the same endpoint
    at once, twelve times. Observed on 1bb4dd4f: GREEN."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
        b = await _signup(c)
        for _ in range(12):
            ep = _ep()
            ra, rb = await asyncio.gather(
                _subscribe(c, a, a["workspace_id"], ep),
                _subscribe(c, b, b["workspace_id"], ep, auth=OTHER_AUTH),
            )
            codes = sorted((ra.status_code, rb.status_code))
            assert codes == [204, 409], (ra.text, rb.text)
            holders = _owner_sql(
                "SELECT DISTINCT user_id FROM push_subscriptions WHERE endpoint = :e", e=ep
            )
            owner = _owner_sql("SELECT user_id FROM push_endpoint_owners WHERE endpoint = :e", e=ep)
            assert len(holders) == 1 and [o[0] for o in owner] == [holders[0][0]]


async def test_d_concurrent_double_registration_by_the_same_person() -> None:
    """The same browser registering twice at once (two tabs). Not a theft;
    checked that it is not reported as one. Observed on 1bb4dd4f: RED, in
    each of 8 rounds one of the two got 409 notification.push_endpoint_taken."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
        org = a["workspace_id"]
        results = []
        for _ in range(8):
            ep = _ep()
            r1, r2 = await asyncio.gather(_subscribe(c, a, org, ep), _subscribe(c, a, org, ep))
            results.append((r1.status_code, r2.status_code))
    assert all(x == (204, 204) for x in results), results


async def test_d_a_removed_members_endpoint_stays_theirs() -> None:
    """A is removed from the workspace; B, still a member, registers A's
    endpoint there. Observed on 1bb4dd4f: GREEN (409); A's row stays in the
    workspace it left (recorded in the report as retention, not theft)."""
    ep = _ep()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _signup(c)
        org = owner["workspace_id"]
        a_email, b_email = _email(), _email()
        a = await _signup(c, a_email)
        b = await _signup(c, b_email)
        async with tenant_session(org, owner["user_id"]) as s:
            for e in (a_email, b_email):
                await mem_svc.add_member(
                    s,
                    org_id=uuid.UUID(org),
                    actor_id=uuid.UUID(owner["user_id"]),
                    email=e,
                    role="member",
                )
        assert (await _subscribe(c, a, org, ep)).status_code == 204
        async with tenant_session(org, owner["user_id"]) as s:
            await mem_svc.remove_member(
                s,
                org_id=uuid.UUID(org),
                actor_id=uuid.UUID(owner["user_id"]),
                target_user_id=uuid.UUID(a["user_id"]),
            )
        r = await _subscribe(c, b, org, ep, auth=OTHER_AUTH)
    assert r.status_code == 409, r.text
    left = _owner_sql("SELECT user_id FROM push_subscriptions WHERE endpoint = :e", e=ep)
    assert [x[0] for x in left] == [uuid.UUID(a["user_id"])]


async def test_d_pruning_one_persons_device_never_touches_anothers_owner_row() -> None:
    """The release trigger keys on (endpoint, user) of the deleted row. B's
    device is pruned by a dispatch run in A's session while A holds another
    endpoint: A's owner row stays. Observed on 1bb4dd4f: GREEN."""
    ep_a, ep_b = _ep(), _ep()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a, b, org = await _team(c)
        assert (await _subscribe(c, a, org, ep_a)).status_code == 204
        assert (await _subscribe(c, b, org, ep_b)).status_code == 204
        on = await c.put(
            "/notifications/prefs",
            headers=_h(b["token"], org),
            json={"channel": "webpush", "enabled": True},
        )
        assert on.status_code == 200

    class Gone:
        async def send(self, *, channel, target, title, body):  # type: ignore[no-untyped-def]
            from mycelium_core.services.notifications_webpush import WebPushGone

            raise WebPushGone("410")

    async with tenant_session(org, a["user_id"]) as s:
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
            s, org_id=uuid.UUID(org), actor_id=uuid.UUID(a["user_id"]), sender=Gone()
        )
    owners = dict(
        (r[0], r[1])
        for r in _owner_sql(
            "SELECT endpoint, user_id FROM push_endpoint_owners WHERE endpoint IN (:a, :b)",
            a=ep_a,
            b=ep_b,
        )
    )
    assert owners == {ep_a: uuid.UUID(a["user_id"])}


async def test_d_one_statement_deleting_every_row_of_a_device_releases_it() -> None:
    """What a cascade does (person or workspace erased): one DELETE removes
    the device's rows in two workspaces. For the first row the trigger's
    owner DELETE meets the second row through the foreign key and is
    swallowed; for the second it must succeed. Observed on 1bb4dd4f: GREEN.
    (Deleting an organization or a user outright is refused on this schema
    by an append-only table, so the cascade is reproduced by its effect.)"""
    ep = _ep()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
        org1 = a["workspace_id"]
        w2 = await c.post(
            "/workspaces", headers={"Authorization": f"Bearer {a['token']}"}, json={"name": "W2"}
        )
        org2 = w2.json()["id"]
        for org in (org1, org2):
            assert (await _subscribe(c, a, org, ep)).status_code == 204
    _owner_sql("DELETE FROM push_subscriptions WHERE endpoint = :e", e=ep)
    assert _owner_sql("SELECT 1 FROM push_endpoint_owners WHERE endpoint = :e", e=ep) == []


# --- a. who may write a destination -------------------------------------------


@pytest.mark.parametrize("kind", ["human_telegram", "human_direct", "agent_token", "mcp_token"])
async def test_a_no_session_but_a_persons_writes_a_destination(kind: str) -> None:
    """The service asks, whatever route reaches it: the Telegram assistant
    (mediated), internal code (the default kind of tenant_session, which the
    worker uses) and agent tokens. Every write of a destination: register,
    remove a device, mint a link code, unlink. Observed on 1bb4dd4f: GREEN."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
    org, user = uuid.UUID(a["workspace_id"]), uuid.UUID(a["user_id"])
    subject = None if kind in ("human_telegram", "human_direct") else str(uuid.uuid4())
    attempts = {
        "subscribe": lambda s: push_svc.upsert_subscription(
            s, org_id=org, actor_id=user, endpoint=_ep(), p256dh=P256DH, auth=AUTH
        ),
        "unsubscribe": lambda s: push_svc.delete_subscription(
            s, org_id=org, actor_id=user, endpoint=_ep()
        ),
        "mint": lambda s: tl_svc.create_link_code(
            s, org_id=org, user_id=user, bot_username="mycelium_test_bot"
        ),
        "unlink": lambda s: tl_svc.unlink(s, user_id=user),
    }
    refused = {}
    for name, call in attempts.items():
        try:
            async with tenant_session(
                str(org),
                str(user),
                actor_kind=kind,
                actor_subject_id=subject,  # type: ignore[arg-type]
            ) as s:
                await call(s)
            refused[name] = False
        except ForbiddenError:
            refused[name] = True
    assert all(refused.values()), refused


def test_a_mcp_and_cli_surfaces_have_no_destination_write() -> None:
    """Enumerates the MCP catalogue and the CLI sources for a tool or command
    that writes a device or a chat. Observed on 1bb4dd4f: GREEN (only
    set_notification_pref, which writes the caller's switch)."""
    from pathlib import Path

    from mycelium_mcp import tool_scopes

    names = set(tool_scopes.TOOL_SCOPES) if hasattr(tool_scopes, "TOOL_SCOPES") else set()
    if not names:
        src = Path(tool_scopes.__file__).read_text()
        names = {line.split('"')[1] for line in src.splitlines() if line.strip().startswith('"')}
    suspicious = {
        n for n in names if any(k in n for k in ("push", "subscri", "telegram", "link_chat"))
    }
    assert suspicious == set(), suspicious
    root = Path(__file__).resolve().parents[2] / "cli" / "src"
    hits = [
        str(p)
        for p in root.rglob("*.py")
        if "/push/subscribe" in p.read_text() or "/telegram/link" in p.read_text()
    ]
    assert hits == [], hits


# --- e. what the application role may do, read from the catalogue -------------


def test_e_app_role_privileges_are_column_scoped() -> None:
    """Observed on 1bb4dd4f: GREEN."""
    table = {
        (r[0], r[1])
        for r in _owner_sql(
            "SELECT table_name, privilege_type FROM information_schema.role_table_grants "
            "WHERE grantee = 'mycelium_app' AND table_name IN "
            "('push_subscriptions', 'push_endpoint_owners', 'notification_prefs')"
        )
    }
    cols = {
        (r[0], r[1])
        for r in _owner_sql(
            "SELECT table_name, column_name FROM information_schema.column_privileges "
            "WHERE grantee = 'mycelium_app' AND privilege_type = 'UPDATE' AND table_name IN "
            "('push_subscriptions', 'push_endpoint_owners', 'notification_prefs')"
        )
    }
    assert ("push_subscriptions", "UPDATE") not in table
    assert ("notification_prefs", "UPDATE") not in table
    assert {p for t, p in table if t == "push_endpoint_owners"} == {"SELECT", "INSERT", "DELETE"}
    assert cols == {
        ("push_subscriptions", "p256dh"),
        ("push_subscriptions", "auth"),
        ("push_subscriptions", "updated_at"),
        ("notification_prefs", "enabled"),
        ("notification_prefs", "version"),
        ("notification_prefs", "updated_at"),
    }
    fn = dict(
        _owner_sql(
            "SELECT p.proname, has_function_privilege('mycelium_app', p.oid, 'EXECUTE') "
            "FROM pg_proc p WHERE p.proname IN "
            "('push_subscriptions_release_owner', 'telegram_chat_of_member')"
        )
    )
    assert fn == {"push_subscriptions_release_owner": False, "telegram_chat_of_member": True}
    rls = dict(
        _owner_sql(
            "SELECT relname, relrowsecurity FROM pg_class WHERE relname = 'push_endpoint_owners'"
        )
    )
    assert rls == {"push_endpoint_owners": True}


async def test_e_app_role_cannot_write_or_read_another_persons_owner_row() -> None:
    """In A's session: insert an owner row naming B, read B's row, delete
    B's row, retarget A's own subscription. Observed on 1bb4dd4f: GREEN."""
    ep_b = _ep()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a, b, org = await _team(c)
        assert (await _subscribe(c, b, org, ep_b)).status_code == 204
        ep_a = _ep()
        assert (await _subscribe(c, a, org, ep_a)).status_code == 204
    with pytest.raises(sa.exc.DBAPIError):
        async with tenant_session(org, a["user_id"]) as s:
            await s.execute(
                sa.text("INSERT INTO push_endpoint_owners (endpoint, user_id) VALUES (:e, :u)"),
                {"e": _ep(), "u": b["user_id"]},
            )
    async with tenant_session(org, a["user_id"]) as s:
        seen = (
            await s.execute(
                sa.text("SELECT count(*) FROM push_endpoint_owners WHERE endpoint = :e"),
                {"e": ep_b},
            )
        ).scalar_one()
        deleted = (
            await s.execute(
                sa.text("DELETE FROM push_endpoint_owners WHERE endpoint = :e"), {"e": ep_b}
            )
        ).rowcount
    assert (seen, deleted) == (0, 0)
    for stmt in (
        "UPDATE push_subscriptions SET endpoint = :x WHERE endpoint = :e",
        "UPDATE push_subscriptions SET user_id = :u WHERE endpoint = :e",
    ):
        with pytest.raises(sa.exc.DBAPIError):
            async with tenant_session(org, a["user_id"]) as s:
                await s.execute(sa.text(stmt), {"x": _ep(), "u": b["user_id"], "e": ep_a})
    assert [
        r[0]
        for r in _owner_sql("SELECT user_id FROM push_endpoint_owners WHERE endpoint = :e", e=ep_b)
    ] == [uuid.UUID(b["user_id"])]


# --- b/c. the send ---------------------------------------------------------------


def _subscription(endpoint: str) -> str:
    point = (
        ec.generate_private_key(ec.SECP256R1())
        .public_key()
        .public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    )
    raw_auth = base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip("=")
    raw_point = base64.urlsafe_b64encode(point).decode().rstrip("=")
    return json.dumps({"endpoint": endpoint, "keys": {"p256dh": raw_point, "auth": raw_auth}})


class _Net(httpx.AsyncBaseTransport):
    def __init__(self, status: int = 201, location: str | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self.status, self.location = status, location

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(
            self.status, headers={"location": self.location} if self.location else {}
        )


def _fixed(addresses: list[str]):  # type: ignore[no-untyped-def]
    async def resolve(host: str, port: int) -> list[str]:
        return addresses

    return resolve


async def _send(sender: WebPushNotificationSender, endpoint: str) -> None:
    await sender.send(
        channel=NotificationChannelKind.webpush, target=_subscription(endpoint), title="T", body="B"
    )


@pytest.mark.parametrize(
    "answer",
    [
        ["0.0.0.0"],  # noqa: S104 -- an address a resolver answers, never bound
        ["::"],
        ["::169.254.169.254"],
        ["2002:a9fe:a9fe::1"],
        ["64:ff9b:1::a9fe:a9fe"],
        ["::ffff:0:a9fe:a9fe"],
        ["fec0::1"],
        ["2001:0:4136:e378:8000:63bf:3fff:fdd2"],
        ["fe80::1%eth0"],
        ["192.0.0.170"],
        ["198.18.0.1"],
        ["224.0.0.1"],
        ["255.255.255.255"],
        ["100.100.100.200"],
        ["fd00:ec2::254"],
        [],
    ],
)
async def test_b_an_allowed_host_that_resolves_to_any_internal_form_is_not_contacted(
    answer: list[str],
) -> None:
    """DNS of a listed host changed after registration. Observed on 1bb4dd4f:
    GREEN for every form."""
    net = _Net()
    sender = WebPushNotificationSender(fallback=None, inner=net, resolve=_fixed(answer))  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="unsafe destination"):
        await _send(sender, _ep())
    assert net.requests == []


SPELLINGS = (
    "https://evil.notify.windows.com.attacker.tld/x",
    "https://attacker-notify.windows.com/x",
    "https://notify.windows.com.attacker.tld/x",
    "https://xn--fcm-9na.googleapis.com/x",
    "https://ｆcm.googleapis.com/x",  # noqa: RUF001 -- the fullwidth f is the attack
    "https://fcm.googleapis.com。/x",
    "https://fcm.googleapis.com./x",
    "https://u:p@fcm.googleapis.com/x",
    "https://fcm.googleapis.com@169.254.169.254/x",
    "https://169.254.169.254\\@fcm.googleapis.com/x",
    "https://169.254.169.254#@fcm.googleapis.com/x",
    "https://169.254.169.254?@fcm.googleapis.com/x",
    "https://[::ffff:a9fe:a9fe]/x",
    "https://0xa9.0xfe.0xa9.0xfe/x",
    "https://169.254.43518/x",
    "https://fcm.googleapis.com:80/x",
    "http://fcm.googleapis.com/x",
)


@pytest.mark.parametrize("endpoint", SPELLINGS)
def test_b_spellings_that_are_not_a_listed_host_are_refused(endpoint: str) -> None:
    """Suffix anchored on a label boundary, IDN, userinfo, fragment tricks.
    Observed on 1bb4dd4f: GREEN."""
    assert endpoint_refusal(endpoint, DEFAULT_PUSH_SERVICE_HOSTS) is not None


FUZZ = (
    "https://evil.com%2f.notify.windows.com/x",
    "https://evil.com;.notify.windows.com/x",
    "https://evil.com。x.notify.windows.com/x",
    "https://evil.com%00.notify.windows.com/x",
    "https://evil.com%40.notify.windows.com/x",
    "https://evil.com&.notify.windows.com/x",
    "https://evil.com!$'()*+,=.notify.windows.com/x",
    "https://evil.comİ.notify.windows.com/x",
    "https://FCM.GOOGLEAPIS.COM/x",
    "https://fcm.googleapis.com:0443/x",
)


@pytest.mark.parametrize("endpoint", FUZZ)
def test_b_what_the_check_accepts_is_what_httpx_connects_to(endpoint: str) -> None:
    """Parser differential: the check reads urlsplit, the transport reads
    httpx. Whatever the check lets through, httpx must name a listed host
    (or refuse to parse). Observed on 1bb4dd4f: GREEN."""
    if endpoint_refusal(endpoint, DEFAULT_PUSH_SERVICE_HOSTS) is not None:
        return
    try:
        host = httpx.URL(endpoint).host
    except httpx.InvalidURL:
        return
    assert host == "fcm.googleapis.com" or host.endswith(".notify.windows.com"), host


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_c_no_redirect_is_followed(status: int) -> None:
    """Observed on 1bb4dd4f: GREEN."""
    net = _Net(status=status, location="https://169.254.169.254/latest/meta-data")
    sender = WebPushNotificationSender(fallback=None, inner=net, resolve=_fixed([PUBLIC]))  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match=str(status)):
        await _send(sender, _ep())
    assert [r.url.host for r in net.requests] == [PUBLIC]


async def test_c_proxy_environment_is_ignored_by_the_real_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTPS_PROXY/ALL_PROXY set: the production transport (no inner seam)
    must still connect directly to the checked address. The real
    AsyncHTTPTransport is stopped at its edge. Observed on 1bb4dd4f: GREEN."""
    import httpcore

    for var in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY"):
        monkeypatch.setenv(var, "http://10.9.9.9:3128")
    seen: list[tuple[object, httpx.Request]] = []

    async def edge(self, request):  # type: ignore[no-untyped-def]
        seen.append((self._pool, request))
        return httpx.Response(201)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", edge)
    sender = WebPushNotificationSender(fallback=None, resolve=_fixed([PUBLIC]))  # type: ignore[arg-type]
    await _send(sender, _ep())
    ((pool, req),) = seen
    assert type(pool) is httpcore.AsyncConnectionPool
    assert req.url.host == PUBLIC
    assert req.extensions["sni_hostname"] == "fcm.googleapis.com"


async def test_c_transport_refuses_plain_http_and_literal_internal() -> None:
    """Observed on 1bb4dd4f: GREEN."""
    net = _Net()
    t = PublicOnlyTransport(net, resolve=_fixed([PUBLIC]))
    async with httpx.AsyncClient(transport=t) as c:
        for url in (
            "http://fcm.googleapis.com/x",
            "https://[::ffff:7f00:1]/x",
            "https://10.0.0.1/",
        ):
            with pytest.raises(OutboundRefused):
                await c.get(url)
    assert net.requests == []


async def test_b_a_row_planted_before_the_deploy_is_never_contacted() -> None:
    """A row whose address is internal, dispatched with the production sender
    over a recording network: never contacted, pruned, owner row released.
    Observed on 1bb4dd4f: GREEN. The database refuses an internal address as
    a key since each service has its own grammar (38a3f0d8), so the row is
    planted under a push service's key: the address is what the send reads."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = await _signup(c)
    org, user = a["workspace_id"], a["user_id"]
    planted = "https://169.254.169.254/latest/bare_cli"
    key = f"https://fcm.googleapis.com/fcm/send/planted{uuid.uuid4().hex}"
    _owner_sql(
        "INSERT INTO push_endpoint_owners (endpoint, user_id) VALUES (:e, :u)", e=key, u=user
    )
    _owner_sql(
        "INSERT INTO push_subscriptions"
        " (id, org_id, user_id, endpoint, endpoint_key, p256dh, auth) "
        "VALUES (gen_random_uuid(), :o, :u, :e, :n, :k, :a)",
        o=org,
        u=user,
        e=planted,
        n=key,
        k=P256DH,
        a=AUTH,
    )
    net = _Net()
    sender = WebPushNotificationSender(fallback=None, inner=net, resolve=_fixed([PUBLIC]))  # type: ignore[arg-type]
    async with tenant_session(org, user) as s:
        await nf.set_pref(
            s,
            org_id=uuid.UUID(org),
            actor_id=uuid.UUID(user),
            channel=NotificationChannelKind.webpush,
            enabled=True,
        )
        await nf.enqueue(
            s,
            org_id=uuid.UUID(org),
            actor_id=uuid.UUID(user),
            user_id=uuid.UUID(user),
            channel=NotificationChannelKind.webpush,
            kind="reminder",
            title="T",
            body="B",
        )
        await nf.dispatch_pending(s, org_id=uuid.UUID(org), actor_id=uuid.UUID(user), sender=sender)
    assert net.requests == []
    assert _owner_sql("SELECT 1 FROM push_subscriptions WHERE endpoint = :e", e=planted) == []
    assert _owner_sql("SELECT 1 FROM push_endpoint_owners WHERE endpoint = :e", e=key) == []


# --- f. Telegram relink ------------------------------------------------------------


async def _mint(c: AsyncClient, who: dict[str, str], org: str) -> str:
    r = await c.post("/telegram/link/request", headers=_h(who["token"], org))
    assert r.status_code == 200, r.text
    return str(r.json()["code"])


async def _start(c: AsyncClient, chat: int, code: str) -> httpx.Response:
    return await c.post(
        "/telegram/webhook",
        headers={"X-Telegram-Bot-Api-Secret-Token": "wh-secret-1234"},
        json={
            "update_id": uuid.uuid4().int & ((1 << 62) - 1),
            "message": {
                "chat": {"id": chat, "type": "private", "username": "u"},
                "text": f"/start {code}",
            },
        },
    )


async def test_f_a_chat_linked_to_one_identity_cannot_be_linked_to_another() -> None:
    """B redeems its own code from the chat A linked. Observed on 1bb4dd4f:
    GREEN for the link (A keeps the chat, B gets none). The webhook itself
    raises IntegrityError (a 500 to Telegram); that path predates 1bb4dd4f."""
    chat = uuid.uuid4().int & 0xFFFFFFFF
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a, b, org = await _team(c)
        assert (await _start(c, chat, await _mint(c, a, org))).status_code == 200
        code_b = await _mint(c, b, org)
        try:
            r = await _start(c, chat, code_b)
            status = r.status_code
        except Exception as exc:  # the ASGI transport re-raises a server error
            status = type(exc).__name__
        links = dict(
            (r[0], r[1])
            for r in _owner_sql(
                "SELECT user_id, chat_id FROM telegram_links WHERE user_id IN (:a, :b)",
                a=a["user_id"],
                b=b["user_id"],
            )
        )
    print("telegram relink webhook status:", status)
    assert links == {uuid.UUID(a["user_id"]): chat}
