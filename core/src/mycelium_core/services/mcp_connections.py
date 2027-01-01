"""Mycelium as an OAuth client of a remote MCP server (docs/adr/0095).

A person names an MCP server; Mycelium discovers its authorization server the
way the MCP authorization specification prescribes, registers itself there
dynamically, sends the person to consent, exchanges the code, and from then on
hands out a valid access token for the connection, refreshing it when needed.
Nothing here knows which server it is talking to: a source adapter (Plaud is
the first) sits on top and calls :func:`access_token`.

The steps, and the choices in each:

- **Discovery** follows the specification's order: the ``resource_metadata``
  named in the server's 401 challenge, then the path-based and root
  well-known protected-resource documents, then the authorization server's
  metadata at the RFC 8414 and OpenID locations (the URL lists come from the
  MCP SDK, ``mcp.client.auth.utils``). The protected-resource document must
  describe a resource on the server's own origin, and the authorization
  server's ``issuer`` must be the one the resource named: a server cannot
  point Mycelium at somebody else's resource, nor an authorization server
  speak for another.
- **Registration** is dynamic (RFC 7591), with the deployment's own callback
  as redirect. A PUBLIC client (``token_endpoint_auth_method: none``, PKCE
  only) whenever the authorization server offers it: no secret to keep and
  none to expire. Otherwise a confidential one, whose secret is stored
  encrypted with its expiry; past the expiry the connection needs a new
  consent, because a new registration is a new client id and the old
  refresh token belongs to the old one. Measured on Plaud (2026-12-04): both
  kinds register with Mycelium's https redirect, and the confidential secret
  expires after 30 days.
- **Consent** carries PKCE S256 and the RFC 8707 ``resource``. The verifier
  never leaves the server: it is stored encrypted on the row, and the
  ``state`` sent through the authorization server is a signed, ten-minute
  token naming the row and a nonce whose SHA-256 the row keeps. The callback
  consumes the nonce, so a state works once.
- **Tokens** are refreshed single-flight: :func:`access_token` takes the row
  with ``SELECT ... FOR UPDATE`` before deciding, so of two callers that both
  see an expired token, one refreshes and the other waits and reads the new
  one. This is not an optimisation. Authorization servers that rotate refresh
  tokens (Plaud does, measured) treat the second use of a spent one as theft
  and revoke the grant. For the same reason the refresh commits in a
  transaction of its own, never in the caller's: a caller that fails after
  the refresh must not roll back the only copy of the new refresh token.
- **Disconnect** revokes at the authorization server (RFC 7009) when it
  advertises a revocation endpoint, records whether that worked, and wipes
  every secret whatever the answer.

Every request goes through :class:`~mycelium_core.outbound_http.PublicOnlyTransport`
(https only, public addresses only, connected to the address checked), with a
deadline and no redirects, and every response body is read with a size cap.
The person is told one thing when a remote cannot be used
(``MCP_SERVER_UNREACHABLE``); the reason, which can name an address, goes to
the log.

What this does not protect against: a compromised application process holds
the key that decrypts the tokens; an authorization server that ignores a
revocation keeps honouring the tokens it issued until they expire (Mycelium
forgets them either way); how long a refresh token lives is the remote's
decision and is not known in advance, so a connection can turn
``reconsent_required`` at any refresh. The discovery and the code exchange run
inside the request's transaction, holding a database connection for at most
the sum of their deadlines.
"""

from __future__ import annotations

import base64
import datetime
import enum
import hashlib
import hmac
import json
import logging
import secrets
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from mcp.client.auth.utils import (
    build_oauth_authorization_server_metadata_discovery_urls,
    build_protected_resource_metadata_discovery_urls,
    extract_field_from_www_auth,
    get_client_metadata_scopes,
)
from mcp.shared.auth import (
    OAuthClientInformationFull,
    OAuthMetadata,
    OAuthToken,
    ProtectedResourceMetadata,
)
from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core import signed_state
from mycelium_core.crypto import decrypt_secret, encrypt_secret
from mycelium_core.db import tenant_session
from mycelium_core.errors import (
    ConflictError,
    DomainError,
    NotFoundError,
    QuotaExceededError,
    UnprocessableError,
)
from mycelium_core.i18n import MessageCode
from mycelium_core.models.ingest_connector import IngestConnector
from mycelium_core.models.mcp_connection import McpConnection, McpConnectionStatus
from mycelium_core.models.membership import Role
from mycelium_core.outbound_http import (
    OutboundRefused,
    PublicOnlyTransport,
    read_capped,
    sendable,
)
from mycelium_core.services import audit
from mycelium_core.services.rbac import require_role

_log = logging.getLogger("mycelium.mcp_connections")

#: Every outbound request: connect, TLS and the whole response.
HTTP_TIMEOUT_SECONDS = 10.0
#: A metadata document, a registration or a token response. Plaud's largest
#: (the authorization server metadata) is under 2 KiB.
MAX_RESPONSE_BYTES = 64 * 1024
#: How long a person has to consent; also the state's lifetime.
PENDING_TTL_SECONDS = 600
#: Consents one person may have open at once. Each start registers a client at
#: a remote and writes a row; a person needs one or two, and the cap keeps a
#: script with a session from turning the start route into a registration
#: flood against a third party.
MAX_PENDING_PER_PERSON = 5
#: An access token this close to expiry is refreshed rather than handed out:
#: the caller still has to reach the server with it.
REFRESH_MARGIN = datetime.timedelta(seconds=60)
#: A registration whose secret expires sooner than this is not reused for a
#: new consent: register again instead.
SECRET_REUSE_MARGIN = datetime.timedelta(days=1)
CLIENT_NAME = "Mycelium"
#: The columns that hold an address of the server, the person's or the remote's.
MAX_ADDRESS_LENGTH = 2048
CALLBACK_PATH = "/api/oauth/mcp/callback"

#: The OAuth errors a token endpoint answers when the grant itself is dead,
#: recorded as ``last_error``. Anything else becomes ``refresh_refused``: the
#: column never holds text a remote chose.
_GRANT_ERRORS = frozenset({"invalid_grant", "invalid_client", "unauthorized_client"})

_MCP_PROBE_BODY = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": CLIENT_NAME, "version": "1"},
    },
}


def callback_url(issuer: str) -> str:
    """The redirect registered at every authorization server: the
    deployment's public origin plus the callback route under ``/api``."""
    return f"{issuer.rstrip('/')}{CALLBACK_PATH}"


def default_http() -> httpx.AsyncClient:
    """The client every call here uses in production. The caller owns it."""
    return httpx.AsyncClient(
        transport=PublicOnlyTransport(),
        timeout=httpx.Timeout(HTTP_TIMEOUT_SECONDS),
        follow_redirects=False,
        trust_env=False,
    )


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _sha256(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _unreachable(reason: str) -> UnprocessableError:
    _log.info("mcp connection: remote unusable: %s", reason)
    return UnprocessableError(MessageCode.MCP_SERVER_UNREACHABLE)


def _unsupported(detail: str) -> UnprocessableError:
    return UnprocessableError(MessageCode.MCP_AUTHORIZATION_UNSUPPORTED, detail=detail)


def validate_server_url(raw: str) -> str:
    """The server URL as stored, or ``MCP_SERVER_URL_INVALID``. Shape only:
    whether it reaches the public internet is decided per request by the
    transport, at the moment of connecting."""
    url = raw.strip()
    if (
        not url
        or len(url) > MAX_ADDRESS_LENGTH
        or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url)
        or "\\" in url
    ):
        raise UnprocessableError(MessageCode.MCP_SERVER_URL_INVALID)
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError as exc:
        raise UnprocessableError(MessageCode.MCP_SERVER_URL_INVALID) from exc
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.fragment
        or "#" in url
    ):
        raise UnprocessableError(MessageCode.MCP_SERVER_URL_INVALID)
    return url


def _origin(url: str) -> tuple[str, str, int]:
    p = urlsplit(url)
    return (p.scheme, (p.hostname or "").lower(), p.port or 443)


def _https(value: Any, what: str) -> str:
    url = str(value)
    if urlsplit(url).scheme != "https":
        raise _unsupported(f"the {what} is not https")
    return url


# --- outbound requests ----------------------------------------------------------


async def _call(
    http: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    data: Mapping[str, str] | None = None,
    json_body: Any = None,
    read_body: bool = True,
) -> tuple[httpx.Response, bytes]:
    """One request with the module's bounds. A transport failure (including a
    refusal by the public-address guard) is ``MCP_SERVER_UNREACHABLE``, and so
    is an address no request can be made of, whoever wrote it: the person, or
    the remote in its metadata."""
    hdrs = {"Accept-Encoding": "identity", **(headers or {})}
    try:
        async with http.stream(
            method, sendable(url), headers=hdrs, data=data, json=json_body
        ) as resp:
            body = await read_capped(resp, MAX_RESPONSE_BYTES) if read_body else b""
            return resp, body
    except httpx.HTTPError as exc:
        raise _unreachable(f"{method} {url}: {exc!r}") from None


def _json(body: bytes) -> Any:
    try:
        return json.loads(body)
    except ValueError:
        return None


@dataclass(frozen=True)
class Discovery:
    resource: str
    issuer: str
    metadata: OAuthMetadata
    scope: str | None


async def discover(http: httpx.AsyncClient, server_url: str) -> Discovery:
    """What the MCP authorization specification has a client find before it
    can ask for consent. Refuses a server that does not need authorization,
    or whose authorization server offers no PKCE S256 or no dynamic
    registration."""
    probe, _ = await _call(
        http,
        "POST",
        server_url,
        headers={
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json_body=_MCP_PROBE_BODY,
        read_body=False,
    )
    www_metadata = www_scope = None
    if probe.status_code == 401:
        www_metadata = extract_field_from_www_auth(probe, "resource_metadata")
        www_scope = extract_field_from_www_auth(probe, "scope")
    elif 200 <= probe.status_code < 300:
        raise _unsupported("the server asks for no authorization")

    prm: ProtectedResourceMetadata | None = None
    for url in build_protected_resource_metadata_discovery_urls(www_metadata, server_url):
        resp, body = await _call(http, "GET", url, headers={"Accept": "application/json"})
        if resp.status_code != 200:
            continue
        try:
            prm = ProtectedResourceMetadata.model_validate_json(body)
        except ValidationError:
            continue
        break

    if prm is not None:
        resource = str(prm.resource)
        if _origin(resource) != _origin(server_url):
            raise _unreachable(f"resource {resource} is not on the origin of {server_url}")
        as_url: str | None = str(prm.authorization_servers[0])
    else:
        # The 2025-03-26 revision: no resource document, the authorization
        # server is the MCP server's own origin.
        resource = server_url
        as_url = None

    asm: OAuthMetadata | None = None
    for url in build_oauth_authorization_server_metadata_discovery_urls(as_url, server_url):
        resp, body = await _call(http, "GET", url, headers={"Accept": "application/json"})
        if resp.status_code == 200:
            try:
                asm = OAuthMetadata.model_validate_json(body)
            except ValidationError:
                asm = None
            if asm is not None:
                break
            continue
        if 400 <= resp.status_code < 500:
            continue
        break
    if asm is None:
        raise _unreachable(f"no authorization server metadata for {server_url}")

    issuer = str(asm.issuer)
    expected_issuer = as_url or "{}://{}".format(*urlsplit(server_url)[:2])
    if issuer.rstrip("/") != expected_issuer.rstrip("/"):
        raise _unreachable(f"issuer {issuer} is not {expected_issuer}")
    if "code" not in asm.response_types_supported:
        raise _unsupported("no authorization code flow")
    if "S256" not in (asm.code_challenge_methods_supported or []):
        raise _unsupported("no PKCE with S256")
    if asm.grant_types_supported is not None and (
        "authorization_code" not in asm.grant_types_supported
    ):
        raise _unsupported("no authorization code grant")
    if asm.registration_endpoint is None:
        raise _unsupported("no dynamic client registration")
    for value, what in (
        (asm.authorization_endpoint, "authorization endpoint"),
        (asm.token_endpoint, "token endpoint"),
        (asm.registration_endpoint, "registration endpoint"),
    ):
        _https(value, what)
    if asm.revocation_endpoint is not None:
        _https(asm.revocation_endpoint, "revocation endpoint")
    _check_kept_addresses(resource, issuer, asm)
    return Discovery(
        resource=resource,
        issuer=issuer,
        metadata=asm,
        scope=get_client_metadata_scopes(www_scope, prm, asm),
    )


def _check_kept_addresses(resource: str, issuer: str, asm: OAuthMetadata) -> None:
    """Refuse what the row cannot hold and what could never be called, before a
    client is registered at the remote and the person is sent to consent.

    The token and revocation endpoints are called only later, at the callback
    and at the disconnect: a broken one would be learnt with a consent spent,
    or with tokens alive at the remote and no way to revoke them. The
    registration endpoint is not kept, and is called next. The authorization
    endpoint is opened by the person's browser and never from here, and a
    browser opens names httpx does not (``xn--ls8h``), so only its length
    counts."""
    called = {"token endpoint": str(asm.token_endpoint)}
    if asm.revocation_endpoint is not None:
        called["revocation endpoint"] = str(asm.revocation_endpoint)
    kept = {
        "resource": resource,
        "issuer": issuer,
        "authorization endpoint": str(asm.authorization_endpoint),
        **called,
    }
    for what, address in kept.items():
        if len(address) > MAX_ADDRESS_LENGTH:
            raise _unreachable(f"the {what} is {len(address)} characters long")
    for what, address in called.items():
        try:
            sendable(address)
        except OutboundRefused as exc:
            raise _unreachable(f"the {what} {address}: {exc.reason}") from None


def _auth_method(asm: OAuthMetadata) -> str:
    # RFC 8414: an absent list means client_secret_basic only.
    offered = asm.token_endpoint_auth_methods_supported or ["client_secret_basic"]
    for method in ("none", "client_secret_basic", "client_secret_post"):
        if method in offered:
            return method
    raise _unsupported("no client authentication method Mycelium supports")


@dataclass(frozen=True)
class Registration:
    client_id: str
    auth_method: str
    client_secret: str | None
    secret_expires_at: datetime.datetime | None


async def register(
    http: httpx.AsyncClient, discovery: Discovery, *, redirect_uri: str
) -> Registration:
    method = _auth_method(discovery.metadata)
    payload: dict[str, Any] = {
        "client_name": CLIENT_NAME,
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": method,
    }
    if discovery.scope:
        payload["scope"] = discovery.scope
    resp, body = await _call(
        http,
        "POST",
        str(discovery.metadata.registration_endpoint),
        headers={"Accept": "application/json"},
        json_body=payload,
    )
    if resp.status_code not in (200, 201):
        _log.info("mcp connection: registration refused: HTTP %s", resp.status_code)
        raise UnprocessableError(MessageCode.MCP_REGISTRATION_FAILED)
    try:
        info = OAuthClientInformationFull.model_validate_json(body)
    except ValidationError:
        raise _unreachable("registration answer is not a client registration") from None
    granted = info.token_endpoint_auth_method or method
    if not info.client_id or granted not in ("none", "client_secret_basic", "client_secret_post"):
        raise UnprocessableError(MessageCode.MCP_REGISTRATION_FAILED)
    if granted != "none" and not info.client_secret:
        raise UnprocessableError(MessageCode.MCP_REGISTRATION_FAILED)
    expires = None
    if granted != "none" and info.client_secret_expires_at:  # 0 means never
        expires = datetime.datetime.fromtimestamp(info.client_secret_expires_at, datetime.UTC)
    return Registration(
        client_id=info.client_id,
        auth_method=granted,
        client_secret=info.client_secret if granted != "none" else None,
        secret_expires_at=expires,
    )


def _client_auth(row: McpConnection, form: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """The token-endpoint form and headers with the client's authentication
    added: the id in the form for a public client, HTTP Basic or the form
    for a confidential one (RFC 6749 section 2.3.1)."""
    headers = {"Accept": "application/json"}
    client_id = row.client_id or ""
    secret = decrypt_secret(row.client_secret_encrypted) if row.client_secret_encrypted else None
    method = row.token_endpoint_auth_method
    if method == "client_secret_basic" and secret is not None:
        pair = f"{quote(client_id, safe='')}:{quote(secret, safe='')}".encode()
        headers["Authorization"] = "Basic " + base64.b64encode(pair).decode("ascii")
    elif method == "client_secret_post" and secret is not None:
        form = {**form, "client_id": client_id, "client_secret": secret}
    else:
        form = {**form, "client_id": client_id}
    return form, headers


def _store_tokens(row: McpConnection, token: OAuthToken, now: datetime.datetime) -> None:
    row.access_token_encrypted = encrypt_secret(token.access_token)
    row.access_token_expires_at = (
        now + datetime.timedelta(seconds=token.expires_in) if token.expires_in else None
    )
    # A rotating server sends a new refresh token on every refresh; one that
    # does not rotate omits it, and the one held stays valid.
    if token.refresh_token:
        row.refresh_token_encrypted = encrypt_secret(token.refresh_token)


def _parse_token(body: bytes) -> OAuthToken | None:
    try:
        return OAuthToken.model_validate_json(body)
    except ValidationError:
        return None


# --- the person's operations ----------------------------------------------------


async def _get_owned(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    connection_id: uuid.UUID,
    lock: bool = False,
) -> McpConnection:
    """The connection if it is ``actor_id``'s. Row-level security already
    hides everybody else's; the owner test here is the same rule stated
    where the code reads it, and both answer "not found"."""
    await require_role(session, org_id, actor_id, Role.member)
    stmt = select(McpConnection).where(
        McpConnection.id == connection_id,
        McpConnection.org_id == org_id,
        McpConnection.owner_user_id == actor_id,
    )
    if lock:
        stmt = stmt.with_for_update()
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise NotFoundError(MessageCode.MCP_CONNECTION_NOT_FOUND)
    return row


async def list_mine(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID
) -> list[McpConnection]:
    await require_role(session, org_id, actor_id, Role.member)
    stmt = (
        select(McpConnection)
        .where(McpConnection.org_id == org_id, McpConnection.owner_user_id == actor_id)
        .order_by(McpConnection.created_at.desc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def get_mine(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, connection_id: uuid.UUID
) -> McpConnection:
    return await _get_owned(session, org_id=org_id, actor_id=actor_id, connection_id=connection_id)


@dataclass(frozen=True)
class ConsentStart:
    connection: McpConnection
    authorize_url: str


async def _begin_consent(
    session: AsyncSession,
    http: httpx.AsyncClient,
    row: McpConnection,
    *,
    redirect_uri: str,
) -> str:
    """Discover, register if the held registration cannot be reused, and arm
    the row for one callback. Returns the authorization URL."""
    found = await discover(http, row.server_url)
    now = _now()
    reusable = (
        row.client_id is not None
        and row.redirect_uri == redirect_uri
        and row.issuer == found.issuer
        and (
            row.client_secret_expires_at is None
            or row.client_secret_expires_at > now + SECRET_REUSE_MARGIN
        )
    )
    if not reusable:
        reg = await register(http, found, redirect_uri=redirect_uri)
        row.client_id = reg.client_id
        row.token_endpoint_auth_method = reg.auth_method
        row.client_secret_encrypted = (
            encrypt_secret(reg.client_secret) if reg.client_secret else None
        )
        row.client_secret_expires_at = reg.secret_expires_at
    asm = found.metadata
    row.resource = found.resource
    row.issuer = found.issuer
    row.authorization_endpoint = str(asm.authorization_endpoint)
    row.token_endpoint = str(asm.token_endpoint)
    row.revocation_endpoint = str(asm.revocation_endpoint) if asm.revocation_endpoint else None
    row.scope = found.scope
    row.redirect_uri = redirect_uri

    verifier = secrets.token_urlsafe(48)  # 64 characters, inside RFC 7636's 43..128
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    nonce = secrets.token_urlsafe(32)
    row.pkce_verifier_encrypted = encrypt_secret(verifier)
    row.state_nonce_sha256 = _sha256(nonce)
    row.pending_expires_at = now + datetime.timedelta(seconds=PENDING_TTL_SECONDS)
    row.version += 1
    await session.flush()

    state = signed_state.issue(
        {
            "k": "mcp",
            "o": str(row.org_id),
            "u": str(row.owner_user_id),
            "c": str(row.id),
            "n": nonce,
        },
        ttl_seconds=PENDING_TTL_SECONDS,
    )
    params: dict[str, str] = {
        "response_type": "code",
        "client_id": row.client_id or "",
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "resource": found.resource,
    }
    if found.scope:
        params["scope"] = found.scope
    return str(httpx.URL(row.authorization_endpoint).copy_merge_params(params))


async def start_connection(
    session: AsyncSession,
    http: httpx.AsyncClient,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    name: str,
    server_url: str,
    redirect_uri: str,
) -> ConsentStart:
    """A new connection, waiting for the person's consent at the server."""
    await require_role(session, org_id, actor_id, Role.member)
    url = validate_server_url(server_url)
    now = _now()
    # Consents nobody finished are dropped once their state has expired: the
    # row never held a token, only a registration and a verifier.
    await session.execute(
        delete(McpConnection).where(
            McpConnection.org_id == org_id,
            McpConnection.owner_user_id == actor_id,
            McpConnection.status == McpConnectionStatus.pending,
            McpConnection.pending_expires_at < now,
        )
    )
    open_now = (
        await session.execute(
            select(func.count())
            .select_from(McpConnection)
            .where(
                McpConnection.org_id == org_id,
                McpConnection.owner_user_id == actor_id,
                McpConnection.pending_expires_at >= now,
            )
        )
    ).scalar_one()
    if open_now >= MAX_PENDING_PER_PERSON:
        raise QuotaExceededError(MessageCode.MCP_TOO_MANY_PENDING)
    row = McpConnection(
        org_id=org_id,
        owner_user_id=actor_id,
        name=name.strip()[:120] or url,
        server_url=url,
        status=McpConnectionStatus.pending,
        version=1,
    )
    session.add(row)
    await session.flush()
    authorize = await _begin_consent(session, http, row, redirect_uri=redirect_uri)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="mcp_connection",
        entity_id=row.id,
        action="create",
        diff={
            "server_url": url,
            "issuer": row.issuer,
            "auth_method": row.token_endpoint_auth_method,
        },
    )
    return ConsentStart(connection=row, authorize_url=authorize)


async def restart_consent(
    session: AsyncSession,
    http: httpx.AsyncClient,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    connection_id: uuid.UUID,
    redirect_uri: str,
) -> ConsentStart:
    """A new consent on an existing connection: after ``reconsent_required``,
    or to replace a grant that still works. The tokens held stay in use until
    the new consent replaces them."""
    row = await _get_owned(
        session, org_id=org_id, actor_id=actor_id, connection_id=connection_id, lock=True
    )
    if row.status is McpConnectionStatus.revoked:
        raise UnprocessableError(MessageCode.MCP_CONNECTION_REVOKED)
    authorize = await _begin_consent(session, http, row, redirect_uri=redirect_uri)
    return ConsentStart(connection=row, authorize_url=authorize)


class ConsentOutcome(enum.StrEnum):
    """What the callback tells the browser, as a query value on the settings
    page. Never a remote's text, never a token."""

    connected = "connected"
    denied = "denied"
    failed = "failed"
    invalid = "invalid"


@dataclass(frozen=True)
class _StateClaims:
    org_id: uuid.UUID
    user_id: uuid.UUID
    connection_id: uuid.UUID
    nonce: str


def _claims(state: str) -> _StateClaims | None:
    try:
        payload = signed_state.verify(state)
        if payload.get("k") != "mcp":
            return None
        return _StateClaims(
            org_id=uuid.UUID(payload["o"]),
            user_id=uuid.UUID(payload["u"]),
            connection_id=uuid.UUID(payload["c"]),
            nonce=str(payload["n"]),
        )
    except (DomainError, KeyError, ValueError, TypeError):
        return None


async def complete_consent(
    http: httpx.AsyncClient,
    *,
    state: str,
    code: str | None,
    error: str | None,
) -> ConsentOutcome:
    """The public callback's whole job. Opens its own transaction for the
    workspace and person the state names; the state must be signed, fresh,
    name an armed row of that person, and carry the nonce the row holds.
    The nonce is consumed before anything else, so a replayed callback is
    ``invalid`` even if the first one failed later."""
    claims = _claims(state)
    if claims is None:
        return ConsentOutcome.invalid
    async with tenant_session(str(claims.org_id), str(claims.user_id)) as session:
        try:
            row = await _get_owned(
                session,
                org_id=claims.org_id,
                actor_id=claims.user_id,
                connection_id=claims.connection_id,
                lock=True,
            )
        except DomainError:
            # Gone, someone else's, or the person left the workspace.
            return ConsentOutcome.invalid
        now = _now()
        if (
            row.state_nonce_sha256 is None
            or row.pending_expires_at is None
            or row.pending_expires_at <= now
            or not hmac.compare_digest(row.state_nonce_sha256, _sha256(claims.nonce))
        ):
            return ConsentOutcome.invalid
        verifier = decrypt_secret(row.pkce_verifier_encrypted or "")
        row.state_nonce_sha256 = None
        row.pkce_verifier_encrypted = None
        row.pending_expires_at = None
        row.version += 1
        had_grant = row.status is McpConnectionStatus.active

        outcome, reason = ConsentOutcome.connected, ""
        if error or not code:
            outcome, reason = ConsentOutcome.denied, "consent_denied"
        else:
            form, headers = _client_auth(
                row,
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": row.redirect_uri or "",
                    "code_verifier": verifier,
                    "resource": row.resource or row.server_url,
                },
            )
            try:
                resp, body = await _call(
                    http, "POST", row.token_endpoint or "", headers=headers, data=form
                )
                token = _parse_token(body) if resp.status_code == 200 else None
                if token is None:
                    _log.info("mcp connection: code exchange refused: HTTP %s", resp.status_code)
            except UnprocessableError:
                token = None
            if token is None:
                outcome, reason = ConsentOutcome.failed, "exchange_failed"
            else:
                _store_tokens(row, token, now)
                row.status = McpConnectionStatus.active
                row.connected_at = row.connected_at or now
                row.last_error = None
        if outcome is not ConsentOutcome.connected:
            row.last_error = reason
            # A grant that worked before this attempt keeps working.
            if not had_grant:
                row.status = McpConnectionStatus.reconsent_required
        await session.flush()
        await audit.log(
            session,
            org_id=claims.org_id,
            actor_id=claims.user_id,
            entity="mcp_connection",
            entity_id=row.id,
            action="consent",
            diff={"outcome": outcome.value},
        )
    return outcome


async def disconnect(
    session: AsyncSession,
    http: httpx.AsyncClient,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    connection_id: uuid.UUID,
) -> McpConnection:
    """Revoke at the authorization server when it offers revocation, then
    forget every secret. Idempotent. Mycelium forgets the tokens whatever
    the remote answers; ``last_error`` says whether the remote confirmed."""
    row = await _get_owned(
        session, org_id=org_id, actor_id=actor_id, connection_id=connection_id, lock=True
    )
    if row.status is McpConnectionStatus.revoked:
        return row
    revoked_remotely: bool | None = None
    if row.revocation_endpoint:
        revoked_remotely = True
        for enc, hint in (
            (row.refresh_token_encrypted, "refresh_token"),
            (row.access_token_encrypted, "access_token"),
        ):
            if not enc:
                continue
            form, headers = _client_auth(
                row, {"token": decrypt_secret(enc), "token_type_hint": hint}
            )
            try:
                resp, _ = await _call(
                    http, "POST", row.revocation_endpoint, headers=headers, data=form
                )
                # RFC 7009: 200 whether or not the token was still valid.
                if resp.status_code != 200:
                    revoked_remotely = False
            except UnprocessableError:
                revoked_remotely = False
    row.access_token_encrypted = None
    row.access_token_expires_at = None
    row.refresh_token_encrypted = None
    row.client_secret_encrypted = None
    row.pkce_verifier_encrypted = None
    row.state_nonce_sha256 = None
    row.pending_expires_at = None
    row.status = McpConnectionStatus.revoked
    row.last_error = "revocation_failed" if revoked_remotely is False else None
    row.version += 1
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="mcp_connection",
        entity_id=row.id,
        action="disconnect",
        diff={"revoked_remotely": revoked_remotely},
    )
    return row


async def delete_disconnected(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    connection_id: uuid.UUID,
) -> None:
    """Delete a disconnected connection, so it does not stay as a dead row.

    Only a disconnected one: Disconnect is the step that revokes the tokens at
    the server and forgets them, and deleting is never a shortcut around it.
    Refused while a live pull connector reads through it (docs/adr/0097):
    deleting would leave that connector reading from nothing, with no way to
    point it elsewhere. The person revokes the connector first; a revoked one
    keeps its row, and the foreign key clears its reference. The notes it
    wrote are the person's and stay.
    """
    row = await _get_owned(
        session, org_id=org_id, actor_id=actor_id, connection_id=connection_id, lock=True
    )
    if row.status is not McpConnectionStatus.revoked:
        raise ConflictError(MessageCode.MCP_CONNECTION_NOT_DISCONNECTED)
    readers = (
        (
            await session.execute(
                select(IngestConnector.name)
                .where(
                    IngestConnector.org_id == org_id,
                    IngestConnector.mcp_connection_id == row.id,
                    IngestConnector.revoked_at.is_(None),
                )
                .order_by(IngestConnector.name)
            )
        )
        .scalars()
        .all()
    )
    if readers:
        raise ConflictError(MessageCode.MCP_CONNECTION_IN_USE, names=", ".join(readers))
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="mcp_connection",
        entity_id=row.id,
        action="delete",
        diff={"name": row.name, "server_url": row.server_url},
    )
    await session.execute(delete(McpConnection).where(McpConnection.id == row.id))
    session.expunge(row)


# --- tokens for the code that calls the server ------------------------------------


class _Verdict(enum.Enum):
    token = "token"  # noqa: S105 (an outcome label, not a secret)
    reconsent = "reconsent"
    revoked = "revoked"


async def access_token(
    http: httpx.AsyncClient,
    *,
    org_id: uuid.UUID,
    owner_id: uuid.UUID,
    connection_id: uuid.UUID,
) -> str:
    """A bearer the server accepts now, refreshed if needed.

    Runs in a transaction of its own (see the module docstring for why) and
    holds the row's lock across the refresh, so concurrent callers refresh
    once. Raises ``MCP_RECONSENT_REQUIRED`` when only the person can restore
    the connection, after recording why; ``MCP_SERVER_UNREACHABLE`` when the
    authorization server could not be used this time, with nothing changed,
    so a later call retries."""
    verdict = _Verdict.token
    token_value = ""
    marked = False
    async with tenant_session(str(org_id), str(owner_id), actor_kind="system") as session:
        row = (
            await session.execute(
                select(McpConnection)
                .where(
                    McpConnection.id == connection_id,
                    McpConnection.org_id == org_id,
                    McpConnection.owner_user_id == owner_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise NotFoundError(MessageCode.MCP_CONNECTION_NOT_FOUND)
        now = _now()
        if row.status is McpConnectionStatus.revoked:
            verdict = _Verdict.revoked
        elif row.status is not McpConnectionStatus.active or not row.access_token_encrypted:
            verdict = _Verdict.reconsent
        elif row.access_token_expires_at is None or row.access_token_expires_at > (
            now + REFRESH_MARGIN
        ):
            token_value = decrypt_secret(row.access_token_encrypted)
        elif not row.refresh_token_encrypted:
            verdict, marked = _mark_reconsent(row, "no_refresh_token"), True
        elif row.client_secret_expires_at is not None and row.client_secret_expires_at <= now:
            verdict, marked = _mark_reconsent(row, "client_secret_expired"), True
        else:
            form, headers = _client_auth(
                row,
                {
                    "grant_type": "refresh_token",
                    "refresh_token": decrypt_secret(row.refresh_token_encrypted),
                    "resource": row.resource or row.server_url,
                },
            )
            resp, body = await _call(
                http, "POST", row.token_endpoint or "", headers=headers, data=form
            )
            token = _parse_token(body) if resp.status_code == 200 else None
            if token is not None:
                _store_tokens(row, token, now)
                row.last_refreshed_at = now
                row.last_error = None
                row.version += 1
                token_value = token.access_token
            elif resp.status_code in (400, 401):
                answered = _json(body)
                code = answered.get("error") if isinstance(answered, dict) else None
                verdict = _mark_reconsent(row, code if code in _GRANT_ERRORS else "refresh_refused")
                marked = True
            else:
                raise _unreachable(f"refresh answered HTTP {resp.status_code}")
        if marked:
            await session.flush()
            await audit.log(
                session,
                org_id=org_id,
                actor_id=owner_id,
                entity="mcp_connection",
                entity_id=row.id,
                action="reconsent_required",
                diff={"reason": row.last_error},
            )
    if verdict is _Verdict.revoked:
        raise UnprocessableError(MessageCode.MCP_CONNECTION_REVOKED)
    if verdict is _Verdict.reconsent:
        raise DomainError(MessageCode.MCP_RECONSENT_REQUIRED)
    return token_value


def _mark_reconsent(row: McpConnection, reason: str) -> _Verdict:
    row.status = McpConnectionStatus.reconsent_required
    row.access_token_encrypted = None
    row.access_token_expires_at = None
    row.last_error = reason
    row.version += 1
    return _Verdict.reconsent


__all__ = [
    "CALLBACK_PATH",
    "ConsentOutcome",
    "ConsentStart",
    "Discovery",
    "Registration",
    "access_token",
    "callback_url",
    "complete_consent",
    "default_http",
    "delete_disconnected",
    "disconnect",
    "discover",
    "get_mine",
    "list_mine",
    "register",
    "restart_consent",
    "start_connection",
    "validate_server_url",
]
