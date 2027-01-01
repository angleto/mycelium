"""Mycelium as an OAuth client of a remote MCP server (docs/adr/0095).

Against the real engine, because two of the properties are the database's: a
connection is visible to its owner only (row-level security), and a refresh is
single-flight (a row lock). The remote is ``_fake_mcp_auth_server``, reached
through the real ``PublicOnlyTransport``: the address check under test is the
production one, only the name resolution and the wire are faked.
"""

from __future__ import annotations

import asyncio
import datetime
import uuid
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from _fake_mcp_auth_server import EVIL_HOST, SERVER_URL, FakeMcpAuthServer
from sqlalchemy import select, text, update

from mycelium_core import google_oauth_state, signed_state
from mycelium_core.crypto import decrypt_secret, encrypt_secret
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import DomainError, NotFoundError, QuotaExceededError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.mcp_connection import McpConnection, McpConnectionStatus
from mycelium_core.models.membership import Membership, Role
from mycelium_core.outbound_http import OutboundRefused, PublicOnlyTransport
from mycelium_core.services import mcp_connections as svc
from mycelium_core.services.auth import signup

REDIRECT = "https://mycelium.test/api/oauth/mcp/callback"
Outcome = svc.ConsentOutcome


async def _person(org_name: str = "Sources") -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name=org_name,
        )
    return r.org_id, r.user_id


async def _member_of(org: uuid.UUID, owner: uuid.UUID) -> uuid.UUID:
    _, user = await _person("Other")
    async with tenant_session(str(org), str(owner)) as s:
        s.add(Membership(org_id=org, user_id=user, role=Role.member))
        await s.flush()
    return user


def _http(fake: FakeMcpAuthServer) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=PublicOnlyTransport(fake.transport(), resolve=fake.resolver),
        timeout=5.0,
        follow_redirects=False,
        trust_env=False,
    )


async def _start(
    fake: FakeMcpAuthServer, org: uuid.UUID, user: uuid.UUID, url: str = SERVER_URL
) -> svc.ConsentStart:
    async with tenant_session(str(org), str(user)) as s, _http(fake) as http:
        return await svc.start_connection(
            s,
            http,
            org_id=org,
            actor_id=user,
            name="Recorder",
            server_url=url,
            redirect_uri=REDIRECT,
        )


async def _complete(fake: FakeMcpAuthServer, start: svc.ConsentStart) -> Outcome:
    code, state = fake.consent(start.authorize_url)
    async with _http(fake) as http:
        return await svc.complete_consent(http, state=state, code=code, error=None)


async def _connected(
    fake: FakeMcpAuthServer,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    org, user = await _person()
    start = await _start(fake, org, user)
    assert await _complete(fake, start) is Outcome.connected
    return org, user, start.connection.id


async def _row(org: uuid.UUID, user: uuid.UUID, cid: uuid.UUID) -> McpConnection:
    async with tenant_session(str(org), str(user)) as s:
        row = (await s.execute(select(McpConnection).where(McpConnection.id == cid))).scalar_one()
        s.expunge(row)
        return row


async def _token(fake: FakeMcpAuthServer, org: uuid.UUID, user: uuid.UUID, cid: uuid.UUID) -> str:
    async with _http(fake) as http:
        return await svc.access_token(http, org_id=org, owner_id=user, connection_id=cid)


async def _expire_access_token(org: uuid.UUID, user: uuid.UUID, cid: uuid.UUID) -> None:
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(
            update(McpConnection)
            .where(McpConnection.id == cid)
            .values(access_token_expires_at=datetime.datetime.now(datetime.UTC))
        )


# --- connecting -------------------------------------------------------------------


async def test_a_public_client_connects_end_to_end() -> None:
    fake = FakeMcpAuthServer(auth_methods=["none", "client_secret_basic"])
    org, user = await _person()
    start = await _start(fake, org, user)

    q = {k: v[0] for k, v in parse_qs(urlsplit(start.authorize_url).query).items()}
    assert q["code_challenge_method"] == "S256"
    assert q["redirect_uri"] == REDIRECT
    assert q["resource"] == SERVER_URL
    assert q["scope"] == "files:read"
    # The verifier never travels: not in the URL, not in the state.
    row = await _row(org, user, start.connection.id)
    assert row.pkce_verifier_encrypted is not None
    verifier = decrypt_secret(row.pkce_verifier_encrypted)
    assert verifier not in start.authorize_url
    assert verifier not in str(signed_state.verify(q["state"]))
    assert row.token_endpoint_auth_method == "none"
    assert row.client_secret_encrypted is None and row.client_secret_expires_at is None

    assert await _complete(fake, start) is Outcome.connected
    row = await _row(org, user, start.connection.id)
    assert row.status is McpConnectionStatus.active
    assert row.pkce_verifier_encrypted is None and row.state_nonce_sha256 is None
    token = await _token(fake, org, user, row.id)
    assert token in fake.grants[0].access
    # Stored as an envelope, never as the token.
    assert token not in (row.access_token_encrypted or "")
    assert fake.grants[0].current_refresh not in (row.refresh_token_encrypted or "")


@pytest.mark.parametrize("method", ["client_secret_basic", "client_secret_post"])
async def test_a_confidential_client_when_none_is_not_offered(method: str) -> None:
    fake = FakeMcpAuthServer(auth_methods=[method])
    org, user, cid = await _connected(fake)
    row = await _row(org, user, cid)
    assert row.token_endpoint_auth_method == method
    assert row.client_secret_encrypted is not None
    assert row.client_secret_expires_at is not None
    lifetime = row.client_secret_expires_at - datetime.datetime.now(datetime.UTC)
    assert datetime.timedelta(days=29) < lifetime <= datetime.timedelta(days=30)
    # The fake authenticates the client the way it registered.
    await _expire_access_token(org, user, cid)
    assert await _token(fake, org, user, cid) in fake.grants[0].access
    assert fake.refreshes == 1


@pytest.mark.parametrize(
    ("www_metadata", "served_at"), [(True, "path"), (False, "path"), (False, "root")]
)
async def test_discovery_follows_the_specification_order(
    www_metadata: bool, served_at: str
) -> None:
    fake = FakeMcpAuthServer(
        www_authenticate_metadata=www_metadata, protected_resource_at=served_at
    )
    await _connected(fake)


async def test_without_a_resource_document_the_server_origin_is_the_authorization_server() -> None:
    """The 2025-03-26 fallback: no protected-resource document, so the
    authorization server metadata is looked for on the MCP server's own
    origin, where this fake has none."""
    fake = FakeMcpAuthServer(www_authenticate_metadata=False, protected_resource_at="none")
    org, user = await _person()
    with pytest.raises(DomainError) as exc:
        await _start(fake, org, user)
    assert exc.value.code is MessageCode.MCP_SERVER_UNREACHABLE
    assert ("GET", "mcp.example.com", "/.well-known/oauth-authorization-server") in fake.requests


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"s256": False}, MessageCode.MCP_AUTHORIZATION_UNSUPPORTED),
        ({"registration": False}, MessageCode.MCP_AUTHORIZATION_UNSUPPORTED),
        ({"auth_methods": ["private_key_jwt"]}, MessageCode.MCP_AUTHORIZATION_UNSUPPORTED),
        ({"refuse_registration": True}, MessageCode.MCP_REGISTRATION_FAILED),
        (
            {"allowed_redirect_prefix": "https://elsewhere.test/"},
            MessageCode.MCP_REGISTRATION_FAILED,
        ),
    ],
)
async def test_what_the_authorization_server_must_offer(
    kwargs: dict[str, object], code: MessageCode
) -> None:
    fake = FakeMcpAuthServer(**kwargs)  # type: ignore[arg-type]
    org, user = await _person()
    with pytest.raises(DomainError) as exc:
        await _start(fake, org, user)
    assert exc.value.code is code
    async with tenant_session(str(org), str(user)) as s:
        assert (await s.execute(select(McpConnection))).first() is None


async def test_open_consents_per_person_are_capped() -> None:
    fake = FakeMcpAuthServer()
    org, user = await _person()
    for _ in range(svc.MAX_PENDING_PER_PERSON):
        await _start(fake, org, user)
    with pytest.raises(QuotaExceededError):
        await _start(fake, org, user)


# --- the callback ---------------------------------------------------------------


async def test_the_callback_works_once() -> None:
    fake = FakeMcpAuthServer()
    org, user = await _person()
    start = await _start(fake, org, user)
    code, state = fake.consent(start.authorize_url)
    async with _http(fake) as http:
        assert (
            await svc.complete_consent(http, state=state, code=code, error=None)
            is Outcome.connected
        )
        assert (
            await svc.complete_consent(http, state=state, code=code, error=None) is Outcome.invalid
        )
    assert len(fake.grants) == 1


async def test_a_state_this_flow_did_not_mint_is_invalid() -> None:
    fake = FakeMcpAuthServer()
    org, user = await _person()
    start = await _start(fake, org, user)
    code, state = fake.consent(start.authorize_url)
    google_state = google_oauth_state.issue_state(user_id=user, org_id=org, scope="calendar")
    body, sig = state.split(".", 1)
    async with _http(fake) as http:
        for bad in (state[:-2] + "xx", f"{body}.{sig[::-1]}", google_state, "", "a.b"):
            assert (
                await svc.complete_consent(http, state=bad, code=code, error=None)
                is Outcome.invalid
            )
        # And the real one still works: the bad ones consumed nothing.
        assert (
            await svc.complete_consent(http, state=state, code=code, error=None)
            is Outcome.connected
        )


async def test_an_expired_consent_is_invalid() -> None:
    fake = FakeMcpAuthServer()
    org, user = await _person()
    start = await _start(fake, org, user)
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(
            update(McpConnection)
            .where(McpConnection.id == start.connection.id)
            .values(pending_expires_at=datetime.datetime.now(datetime.UTC))
        )
    assert await _complete(fake, start) is Outcome.invalid


async def test_a_wrong_verifier_fails_the_exchange() -> None:
    """The authorization server checks PKCE; here the verifier on the row is
    replaced, as if the code had been intercepted and replayed by a party
    without it. The exchange fails and the connection says why."""
    fake = FakeMcpAuthServer()
    org, user = await _person()
    start = await _start(fake, org, user)
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(
            update(McpConnection)
            .where(McpConnection.id == start.connection.id)
            .values(pkce_verifier_encrypted=encrypt_secret("x" * 64))
        )
    assert await _complete(fake, start) is Outcome.failed
    row = await _row(org, user, start.connection.id)
    assert row.status is McpConnectionStatus.reconsent_required
    assert row.last_error == "exchange_failed"
    assert row.access_token_encrypted is None and fake.grants == []


async def test_a_refused_consent_is_recorded() -> None:
    fake = FakeMcpAuthServer()
    org, user = await _person()
    start = await _start(fake, org, user)
    _, state = fake.consent(start.authorize_url)
    async with _http(fake) as http:
        out = await svc.complete_consent(http, state=state, code=None, error="access_denied")
    assert out is Outcome.denied
    row = await _row(org, user, start.connection.id)
    assert (row.status, row.last_error) == (
        McpConnectionStatus.reconsent_required,
        "consent_denied",
    )


async def test_a_new_consent_keeps_the_working_grant_until_it_succeeds() -> None:
    fake = FakeMcpAuthServer()
    org, user, cid = await _connected(fake)
    before = await _token(fake, org, user, cid)
    async with tenant_session(str(org), str(user)) as s, _http(fake) as http:
        again = await svc.restart_consent(
            s, http, org_id=org, actor_id=user, connection_id=cid, redirect_uri=REDIRECT
        )
    # The public registration is reused, not repeated.
    assert len(fake.clients) == 1
    assert await _token(fake, org, user, cid) == before
    _, state = fake.consent(again.authorize_url)
    async with _http(fake) as http:
        assert await svc.complete_consent(http, state=state, code=None, error="x") is Outcome.denied
    row = await _row(org, user, cid)
    assert row.status is McpConnectionStatus.active
    assert await _token(fake, org, user, cid) == before


# --- who sees a connection --------------------------------------------------------


async def test_another_member_and_the_workspace_owner_are_told_it_does_not_exist() -> None:
    fake = FakeMcpAuthServer()
    org, owner = await _person()
    member = await _member_of(org, owner)
    start = await _start(fake, org, member)
    assert await _complete(fake, start) is Outcome.connected
    cid = start.connection.id
    async with tenant_session(str(org), str(owner)) as s, _http(fake) as http:
        assert await svc.list_mine(s, org_id=org, actor_id=owner) == []
        with pytest.raises(NotFoundError):
            await svc.get_mine(s, org_id=org, actor_id=owner, connection_id=cid)
        with pytest.raises(NotFoundError):
            await svc.disconnect(s, http, org_id=org, actor_id=owner, connection_id=cid)
        # The database, not the query, hides it: no filter at all here.
        # Observed failing (2026-12-04, count 1) with the owner clause dropped
        # from the table's row-level security policy.
        assert (await s.execute(text("SELECT count(*) FROM mcp_connections"))).scalar_one() == 0
    async with _http(fake) as http:
        with pytest.raises(NotFoundError):
            await svc.access_token(http, org_id=org, owner_id=owner, connection_id=cid)
    async with tenant_session(str(org), str(member)) as s:
        assert [c.id for c in await svc.list_mine(s, org_id=org, actor_id=member)] == [cid]


# --- tokens -----------------------------------------------------------------------


async def test_concurrent_callers_refresh_once() -> None:
    """Observed failing (2026-12-04) with the ``with_for_update()`` removed
    from ``access_token``: both callers presented the same refresh token, the
    fake treated the second as theft and revoked the grant, and the
    connection turned reconsent_required."""
    fake = FakeMcpAuthServer(refresh_delay=0.2)
    org, user, cid = await _connected(fake)
    await _expire_access_token(org, user, cid)
    a, b = await asyncio.gather(_token(fake, org, user, cid), _token(fake, org, user, cid))
    assert a == b
    assert fake.refreshes == 1
    assert fake.live_grants() == fake.grants
    assert (await _row(org, user, cid)).status is McpConnectionStatus.active


async def test_the_refresh_token_rotates_and_is_kept() -> None:
    fake = FakeMcpAuthServer()
    org, user, cid = await _connected(fake)
    for n in (1, 2, 3):
        await _expire_access_token(org, user, cid)
        await _token(fake, org, user, cid)
        assert fake.refreshes == n
    assert fake.live_grants() == fake.grants


async def test_a_dead_grant_asks_for_a_new_consent_and_stops_calling() -> None:
    fake = FakeMcpAuthServer()
    org, user, cid = await _connected(fake)
    fake.grants[0].revoked = True
    await _expire_access_token(org, user, cid)
    with pytest.raises(DomainError) as exc:
        await _token(fake, org, user, cid)
    assert exc.value.code is MessageCode.MCP_RECONSENT_REQUIRED
    row = await _row(org, user, cid)
    assert (row.status, row.last_error) == (McpConnectionStatus.reconsent_required, "invalid_grant")
    assert row.access_token_encrypted is None
    calls = len(fake.requests)
    with pytest.raises(DomainError) as exc:
        await _token(fake, org, user, cid)
    assert exc.value.code is MessageCode.MCP_RECONSENT_REQUIRED
    assert len(fake.requests) == calls


async def test_an_outage_at_refresh_changes_nothing() -> None:
    fake = FakeMcpAuthServer()
    org, user, cid = await _connected(fake)
    await _expire_access_token(org, user, cid)
    fake.token_status = 503
    with pytest.raises(DomainError) as exc:
        await _token(fake, org, user, cid)
    assert exc.value.code is MessageCode.MCP_SERVER_UNREACHABLE
    assert (await _row(org, user, cid)).status is McpConnectionStatus.active
    fake.token_status = None
    assert await _token(fake, org, user, cid)


async def test_an_expired_client_secret_asks_for_a_new_consent() -> None:
    fake = FakeMcpAuthServer(auth_methods=["client_secret_basic"])
    org, user, cid = await _connected(fake)
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(
            update(McpConnection)
            .where(McpConnection.id == cid)
            .values(client_secret_expires_at=datetime.datetime.now(datetime.UTC))
        )
    await _expire_access_token(org, user, cid)
    with pytest.raises(DomainError) as exc:
        await _token(fake, org, user, cid)
    assert exc.value.code is MessageCode.MCP_RECONSENT_REQUIRED
    assert (await _row(org, user, cid)).last_error == "client_secret_expired"
    assert fake.refreshes == 0


# --- disconnecting ----------------------------------------------------------------


async def test_disconnect_revokes_at_the_server_and_forgets_everything() -> None:
    fake = FakeMcpAuthServer()
    org, user, cid = await _connected(fake)
    access = await _token(fake, org, user, cid)
    refresh = fake.grants[0].current_refresh
    async with tenant_session(str(org), str(user)) as s, _http(fake) as http:
        row = await svc.disconnect(s, http, org_id=org, actor_id=user, connection_id=cid)
        assert row.status is McpConnectionStatus.revoked
        again = await svc.disconnect(s, http, org_id=org, actor_id=user, connection_id=cid)
        assert again.status is McpConnectionStatus.revoked
    assert fake.revoked_tokens == [refresh, access]
    assert fake.live_grants() == []
    row = await _row(org, user, cid)
    assert row.last_error is None
    assert row.access_token_encrypted is row.refresh_token_encrypted is None
    with pytest.raises(DomainError) as exc:
        await _token(fake, org, user, cid)
    assert exc.value.code is MessageCode.MCP_CONNECTION_REVOKED
    async with tenant_session(str(org), str(user)) as s, _http(fake) as http:
        with pytest.raises(DomainError) as exc:
            await svc.restart_consent(
                s, http, org_id=org, actor_id=user, connection_id=cid, redirect_uri=REDIRECT
            )
        assert exc.value.code is MessageCode.MCP_CONNECTION_REVOKED


@pytest.mark.parametrize(
    ("revocation", "status", "error"), [(False, 200, None), (True, 503, "revocation_failed")]
)
async def test_disconnect_without_a_confirmed_revocation(
    revocation: bool, status: int, error: str | None
) -> None:
    fake = FakeMcpAuthServer(revocation=revocation, revoke_status=status)
    org, user, cid = await _connected(fake)
    async with tenant_session(str(org), str(user)) as s, _http(fake) as http:
        await svc.disconnect(s, http, org_id=org, actor_id=user, connection_id=cid)
    row = await _row(org, user, cid)
    assert (row.status, row.last_error) == (McpConnectionStatus.revoked, error)
    assert row.access_token_encrypted is None


# --- where the server may send its requests --------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://mcp.example.com/mcp",
        "https://user:pw@mcp.example.com/mcp",
        "https://mcp.example.com/mcp#x",
        "https:///mcp",
        "ftp://mcp.example.com/",
        "https://mcp.example.com/m cp",
    ],
)
async def test_a_server_url_must_be_plain_https(url: str) -> None:
    fake = FakeMcpAuthServer()
    org, user = await _person()
    with pytest.raises(DomainError) as exc:
        await _start(fake, org, user, url)
    assert exc.value.code is MessageCode.MCP_SERVER_URL_INVALID
    assert fake.requests == []


@pytest.mark.parametrize(
    "url",
    [
        f"https://{EVIL_HOST}/mcp",
        "https://127.0.0.1/mcp",
        "https://169.254.169.254/latest",
        "https://[::1]/mcp",
        "https://[::ffff:10.0.0.1]/mcp",
        "https://unknown.example.com/mcp",
    ],
)
async def test_a_server_off_the_public_internet_is_never_contacted(url: str) -> None:
    fake = FakeMcpAuthServer()
    org, user = await _person()
    with pytest.raises(DomainError) as exc:
        await _start(fake, org, user, url)
    # One answer for every way it failed: the person is not told which.
    # Observed failing (2026-12-04) for every address here but the unknown
    # name with the address check in PublicOnlyTransport disabled: the fake
    # received the requests.
    assert exc.value.code is MessageCode.MCP_SERVER_UNREACHABLE
    assert fake.requests == []


async def test_an_endpoint_learned_from_discovery_is_checked_too() -> None:
    """The resource document names an authorization server on a private
    address: the server must not fetch it on the remote's word."""
    fake = FakeMcpAuthServer(authorization_server_override=f"https://{EVIL_HOST}")
    org, user = await _person()
    with pytest.raises(DomainError) as exc:
        await _start(fake, org, user)
    assert exc.value.code is MessageCode.MCP_SERVER_UNREACHABLE
    assert all(host != EVIL_HOST for _, host, _ in fake.requests)


async def test_a_resource_document_cannot_speak_for_another_origin() -> None:
    fake = FakeMcpAuthServer(resource_override="https://auth.example.com/mcp")
    org, user = await _person()
    with pytest.raises(DomainError) as exc:
        await _start(fake, org, user)
    assert exc.value.code is MessageCode.MCP_SERVER_UNREACHABLE


async def test_the_transport_refuses_plain_http_and_private_names() -> None:
    fake = FakeMcpAuthServer()
    async with _http(fake) as http:
        with pytest.raises(OutboundRefused):
            await http.get("http://mcp.example.com/")
        with pytest.raises(OutboundRefused):
            await http.get(f"https://{EVIL_HOST}/")
    assert fake.requests == []


# --- a stored address no request can be made of -------------------------------------
#
# Discovery refuses one now; a row saved before it did still holds it. Seen
# failing on d87ee7608: ``idna.core.InvalidCodepoint`` out of each of the three
# for the name, an ``ExceptionGroup`` for the port with the real transport.

_UNSENDABLE = ["https://xn--ls8h.example/x", "https://auth.example.com:99999/x"]


async def _store(
    org: uuid.UUID, user: uuid.UUID, cid: uuid.UUID, **values: str | datetime.datetime
) -> None:
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(update(McpConnection).where(McpConnection.id == cid).values(**values))


@pytest.mark.parametrize("address", _UNSENDABLE)
async def test_the_callback_fails_in_its_own_words(address: str) -> None:
    fake = FakeMcpAuthServer()
    org, user = await _person()
    start = await _start(fake, org, user)
    await _store(org, user, start.connection.id, token_endpoint=address)
    assert await _complete(fake, start) is Outcome.failed
    row = await _row(org, user, start.connection.id)
    assert (row.status, row.last_error) == (
        McpConnectionStatus.reconsent_required,
        "exchange_failed",
    )


@pytest.mark.parametrize("address", _UNSENDABLE)
async def test_a_disconnect_still_forgets_every_secret(address: str) -> None:
    fake = FakeMcpAuthServer(auth_methods=["client_secret_basic"])
    org, user, cid = await _connected(fake)
    await _store(org, user, cid, revocation_endpoint=address)
    async with tenant_session(str(org), str(user)) as s, _http(fake) as http:
        await svc.disconnect(s, http, org_id=org, actor_id=user, connection_id=cid)
    row = await _row(org, user, cid)
    assert (row.status, row.last_error) == (McpConnectionStatus.revoked, "revocation_failed")
    assert row.access_token_encrypted is None and row.refresh_token_encrypted is None
    assert row.client_secret_encrypted is None


@pytest.mark.parametrize("address", _UNSENDABLE)
async def test_a_refresh_is_unreachable_and_changes_nothing(address: str) -> None:
    fake = FakeMcpAuthServer()
    org, user, cid = await _connected(fake)
    await _store(org, user, cid, token_endpoint=address)
    await _expire_access_token(org, user, cid)
    before = await _row(org, user, cid)
    with pytest.raises(DomainError) as refused:
        await _token(fake, org, user, cid)
    assert refused.value.code is MessageCode.MCP_SERVER_UNREACHABLE
    after = await _row(org, user, cid)
    assert (after.status, after.version, after.refresh_token_encrypted) == (
        before.status,
        before.version,
        before.refresh_token_encrypted,
    )
    assert after.status is McpConnectionStatus.active


def test_the_length_discovery_accepts_is_the_length_the_row_holds() -> None:
    columns = McpConnection.__table__.c
    assert {
        columns[name].type.length
        for name in (
            "server_url",
            "resource",
            "issuer",
            "authorization_endpoint",
            "token_endpoint",
            "revocation_endpoint",
        )
    } == {svc.MAX_ADDRESS_LENGTH}
