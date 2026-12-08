"""Second-round adversarial verification of task fcdd05c4, by a verifier that
did not write the work, against 992b06fa (branch notify-targets-r2). Each
test's docstring says what was observed there.

The canonicaliser is attacked as a parser differential: spellings the client
sends to one resource must share a key, spellings that reach different
resources must not. "One resource" is decided by RFC 3986 where the push
service follows it, and by the push service's own routing where its source is
public (Mozilla autopush, autoendpoint/src/server.rs: the route is
``/wpush/{api_version}/{token}``, matched on the path alone, the query never
read, no path normalisation middleware).
"""

from __future__ import annotations

import asyncio
import re
import string
import uuid

import httpx
import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from test_verify_fcdd05c4_attacks import (  # type: ignore[import-not-found]
    OTHER_AUTH,
    _email,
    _env,  # noqa: F401  (autouse fixture: VAPID settings, fake Telegram)
    _h,
    _owner_sql,
    _signup,
    _subscribe,
    _team,
)

from mycelium_api.main import app
from mycelium_core.config import get_settings
from mycelium_core.db import tenant_session
from mycelium_core.push_endpoints import (
    CANONICAL_ENDPOINT_PATTERN,
    DEFAULT_PUSH_SERVICE_HOSTS,
    EndpointRefused,
    canonical_endpoint,
    endpoint_refusal,
    normalise_hosts,
)
from mycelium_core.services import memberships as mem_svc
from mycelium_core.services import push_subscriptions as push_svc

HOSTS = normalise_hosts(DEFAULT_PUSH_SERVICE_HOSTS)

# Endpoints in the shape each service hands out (tokens invented).
FCM = "https://fcm.googleapis.com/fcm/send/dXk1:APA91bH-x_y~Z"
MOZ = "https://updates.push.services.mozilla.com/wpush/v2/gAAAAABk-x_Y"
APPLE = "https://web.push.apple.com/QOkLm-x_Y"
WNS = "https://wns2-par02p.notify.windows.com/w/?token=BQYAAAD%2bAb%2fC%3d"
BASES = (FCM, MOZ, APPLE, WNS)


def _key(ep: str) -> str | None:
    try:
        return canonical_endpoint(ep)
    except EndpointRefused:
        return None


def _spellings(ep: str) -> list[str]:
    """Spellings httpx sends to the same resource as ``ep`` under RFC 3986:
    scheme and host case, the default port written or empty, an empty
    query, and every unreserved or sub-delim character of the path or query
    percent-encoded, in upper- and lower-case hex, one at a time."""
    scheme, rest = ep.split("://", 1)
    host, tail = rest.split("/", 1)
    out = [
        "HTTPS://" + rest,
        "Https://" + rest,
        f"{scheme}://{host.upper()}/{tail}",
        f"{scheme}://{host}:443/{tail}",
        f"{scheme}://{host}:/{tail}",
        f"{scheme}://{host}:0443/{tail}",
    ]
    if "?" not in ep:
        out.append(ep + "?")
    keep = set(string.ascii_letters + string.digits + "-._~:@!$'()*,;")
    inside = {j for m in re.finditer(r"%[0-9A-Fa-f]{2}", tail) for j in range(m.start(), m.end())}
    for i, ch in enumerate(tail):
        if ch in keep and i not in inside:
            for fmt in ("%{:02X}", "%{:02x}"):
                out.append(f"{scheme}://{host}/{tail[:i]}{fmt.format(ord(ch))}{tail[i + 1 :]}")
    # Upper/lower hex of encodings already present.
    out.append(re.sub(r"%[0-9A-Fa-f]{2}", lambda m: m.group(0).lower(), ep))
    out.append(re.sub(r"%[0-9A-Fa-f]{2}", lambda m: m.group(0).upper(), ep))
    return out


@pytest.mark.parametrize("ep", BASES, ids=["fcm", "mozilla", "apple", "wns"])
def test_r2_a_every_spelling_of_one_resource_has_one_key(ep: str) -> None:
    """Observed on 992b06fa: GREEN. Every spelling accepted has the base's
    key; none of them is refused (a refused spelling is not a second owner,
    but it is counted so a silent refusal cannot make this vacuous)."""
    base = canonical_endpoint(ep)
    spellings = _spellings(ep)
    assert len(spellings) > 20
    keys = {s: _key(s) for s in spellings}
    assert all(endpoint_refusal(s, HOSTS) is None for s in spellings), [
        (s, endpoint_refusal(s, HOSTS)) for s in spellings if endpoint_refusal(s, HOSTS)
    ]
    assert {k for k in keys.values()} == {base}, {s: k for s, k in keys.items() if k != base}


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (FCM, FCM.replace("x_y", "x_Y")),  # tokens are case-sensitive
        ("https://fcm.googleapis.com/fcm/send/a%2Fb", "https://fcm.googleapis.com/fcm/send/a/b"),
        (
            "https://fcm.googleapis.com/fcm/send/a%2Fb",
            "https://fcm.googleapis.com/fcm/send/a%252Fb",
        ),
        ("https://fcm.googleapis.com/fcm/send/a%3Fb", "https://fcm.googleapis.com/fcm/send/a?b=c"),
        (WNS, WNS.replace("%2bAb", "+Ab")),
        (WNS, WNS.replace("%2b", "%2c")),
    ],
)
def test_r2_a_different_resources_have_different_keys(one: str, other: str) -> None:
    """Observed on 992b06fa: GREEN (the second spelling is refused or keyed
    apart)."""
    assert _key(one) is not None
    assert _key(other) != _key(one)


def test_r2_a_the_database_regex_reads_the_pattern_as_python_does() -> None:
    """The CHECK is the Python pattern handed to PostgreSQL's regex engine.
    Every byte, as itself and percent-encoded in both cases, in a path
    segment, a query name and a query value: PostgreSQL's verdict must be
    Python's, and both must be "is a fixed point of canonical_endpoint".
    Observed on 992b06fa: GREEN (no disagreement over 1 800 strings)."""
    samples: list[str] = []
    for b in range(256):
        for enc in (f"%{b:02X}", f"%{b:02x}", chr(b)):
            samples.append(f"https://fcm.googleapis.com/a{enc}b")
            samples.append(f"https://h.notify.windows.com/w/?t=a{enc}b")
            samples.append(f"https://h.notify.windows.com/w/?a{enc}b=t")
    samples += [
        "https://fcm.googleapis.com/.",
        "https://fcm.googleapis.com/a/..",
        "https://fcm.googleapis.com/..a/",
        "https://fcm.googleapis.com//",
        "https://fcm.googleapis.com?x=y",
        "https://1.2.3.4/x",
    ]
    samples = [s for s in samples if "\x00" not in s]
    rx = re.compile(CANONICAL_ENDPOINT_PATTERN)
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.connect() as conn:
            pg = conn.execute(
                sa.text("SELECT s, s ~ :p FROM unnest(CAST(:ss AS text[])) AS s"),
                {"p": CANONICAL_ENDPOINT_PATTERN, "ss": samples},
            ).all()
    finally:
        engine.dispose()
    disagree = []
    for s, pg_ok in pg:
        py_ok = bool(rx.fullmatch(s))
        fixed = _key(s) == s
        if not (pg_ok == py_ok == fixed):
            disagree.append((s, pg_ok, py_ok, fixed))
    assert disagree == []


# --- b. the one query pair ---------------------------------------------------

QUERY_ALIASES = [
    (MOZ, MOZ + "?x=y"),  # autopush routes on the path; the query is never read
    (FCM, FCM + "?x=y"),
    (APPLE, APPLE + "?x=y"),
]


@pytest.mark.parametrize(("ep", "alias"), QUERY_ALIASES, ids=["mozilla", "fcm", "apple"])
def test_r2_b_a_query_on_a_service_that_hands_out_none_is_not_a_second_key(
    ep: str, alias: str
) -> None:
    """Claim: one query pair is allowed "because WNS endpoints have one".
    Attack: the pair is allowed on every host, so a query appended to an
    endpoint of a service that hands out none is a second key. For Mozilla
    it is measured on the service's source: autoendpoint registers
    ``web::resource(["/wpush/{api_version}/{token}", "/wpush/{token}"])`` and
    ``TokenInfo`` reads only ``match_info``, so ``?x=y`` reaches the same
    token. Observed on 992b06fa: RED for all three, the alias is accepted
    with a key of its own."""
    assert endpoint_refusal(ep, HOSTS) is None
    assert endpoint_refusal(alias, HOSTS) is not None or _key(alias) == _key(ep), (
        _key(ep),
        _key(alias),
    )


async def test_r2_b_another_member_registers_a_mozilla_device_with_a_query_appended() -> None:
    """The same, end to end: B registers A's Firefox endpoint with ``?x=y``.
    Observed on 992b06fa: RED, 204, and B holds a subscription (and an owner
    row) for the push resource A's browser is subscribed at."""
    ep = f"https://updates.push.services.mozilla.com/wpush/v2/{uuid.uuid4().hex}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a, b, org = await _team(c)
        assert (await _subscribe(c, a, org, ep)).status_code == 204
        r = await _subscribe(c, b, org, ep + "?x=y", auth=OTHER_AUTH)
    assert r.status_code in (409, 422), (r.status_code, r.text)
    holders = _owner_sql(
        "SELECT DISTINCT user_id FROM push_subscriptions WHERE endpoint LIKE :p",
        p=ep + "%",
    )
    assert {h[0] for h in holders} == {uuid.UUID(a["user_id"])}


# --- d. the advisory lock and the release trigger -----------------------------


async def _unsubscribe(
    c: AsyncClient, who: dict[str, str], org: str, endpoint: str
) -> httpx.Response:
    return await c.post(
        "/notifications/push/unsubscribe",
        headers=_h(who["token"], org),
        json={"endpoint": endpoint},
    )


async def test_r2_d_unsubscribe_racing_registrations_leaves_one_consistent_owner() -> None:
    """A holds a device in workspace 1. At once: A removes it there, A
    registers it in workspace 2, B registers it in B's own workspace. The
    removal takes no advisory lock and its trigger deletes the owner row
    while a registration may be relying on it. Any outcome is acceptable
    except a 5xx, an owner row without a subscription (a device locked out
    for everyone), or two holders. Observed on 992b06fa: GREEN, 15 rounds."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a_email = _email()
        a = await _signup(c, a_email)
        b = await _signup(c)
        w2_owner = await _signup(c)
        w2 = w2_owner["workspace_id"]
        async with tenant_session(w2, w2_owner["user_id"]) as s:
            await mem_svc.add_member(
                s,
                org_id=uuid.UUID(w2),
                actor_id=uuid.UUID(w2_owner["user_id"]),
                email=a_email,
                role="member",
            )
        for _ in range(15):
            ep = f"https://fcm.googleapis.com/fcm/send/{uuid.uuid4().hex}"
            assert (await _subscribe(c, a, a["workspace_id"], ep)).status_code == 204
            ru, ra, rb = await asyncio.gather(
                _unsubscribe(c, a, a["workspace_id"], ep),
                _subscribe(c, a, w2, ep),
                _subscribe(c, b, b["workspace_id"], ep, auth=OTHER_AUTH),
            )
            codes = (ru.status_code, ra.status_code, rb.status_code)
            assert all(code < 500 for code in codes), (codes, ra.text, rb.text)
            holders = {
                r[0]
                for r in _owner_sql(
                    "SELECT user_id FROM push_subscriptions WHERE endpoint_key = :e", e=ep
                )
            }
            owners = {
                r[0]
                for r in _owner_sql(
                    "SELECT user_id FROM push_endpoint_owners WHERE endpoint = :e", e=ep
                )
            }
            assert len(holders) <= 1 and owners == holders, (codes, holders, owners)


def test_r2_d_the_lock_is_64_bit_and_namespaced() -> None:
    """Reads the statement the service runs: ``hashtextextended`` (64 bits)
    over a namespaced key, so a collision with another endpoint costs a
    wait, never a wrong answer. Observed on 992b06fa: GREEN."""
    import inspect

    src = inspect.getsource(push_svc._hold_endpoint)
    assert "pg_advisory_xact_lock(hashtextextended(" in src
    assert push_svc._LOCK_NAMESPACE


# --- e. the constraint the 409 is keyed on ------------------------------------


def test_r2_e_the_foreign_key_the_service_matches_exists_under_that_name() -> None:
    """Observed on 992b06fa: GREEN. pg_constraint names the FK exactly as
    ``_OWNER_FK``, on (endpoint_key, user_id) -> owners(endpoint, user_id),
    and no other constraint on the table has that name."""
    rows = _owner_sql(
        "SELECT conname, contype, pg_get_constraintdef(oid) FROM pg_constraint"
        " WHERE conrelid = 'push_subscriptions'::regclass AND conname = :n",
        n=push_svc._OWNER_FK,
    )
    assert len(rows) == 1
    assert rows[0][1] == "f"
    assert rows[0][2] == (
        "FOREIGN KEY (endpoint_key, user_id) REFERENCES push_endpoint_owners(endpoint, user_id)"
    )
