"""A remote MCP server and its OAuth authorization server, as an httpx transport.

Used by the tests of ``mycelium_core.services.mcp_connections``. It implements
the contract the service depends on, failures included, rather than answering
whatever a test expects:

- the MCP endpoint answers 401 with a ``WWW-Authenticate`` naming its
  protected-resource metadata (or without the parameter, to exercise the
  well-known fallbacks);
- registration (RFC 7591) refuses a redirect outside the allowed prefix, can
  refuse outright, issues a public client when ``none`` is requested and a
  confidential one with a secret and an expiry otherwise;
- ``/authorize`` (driven by :meth:`FakeMcpAuthServer.consent`, standing in for
  the browser) refuses an unregistered client or redirect with 400, as Plaud
  does (measured 2026-12-04), and binds the code to the client, the redirect,
  the PKCE challenge and the resource;
- ``/token`` checks the client authentication the client registered with, the
  redirect, the PKCE verifier and single use of the code; refresh tokens
  ROTATE, and presenting a spent one revokes the whole grant and answers
  ``invalid_grant`` (refresh-token reuse detection, OAuth 2.0 Security BCP);
- ``/revoke`` (RFC 7009) answers 200 and kills the token.

The service talks to it through the real ``PublicOnlyTransport``, which
rewrites each request to the address it checked, so requests are routed here
by their ``Host`` header. :meth:`resolver` maps the fake names to public
addresses (never contacted: the transport is this object), and
``evil.example.com`` to a private one.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

MCP_HOST = "mcp.example.com"
AUTH_HOST = "auth.example.com"
EVIL_HOST = "evil.example.com"
SERVER_URL = f"https://{MCP_HOST}/mcp"

_ADDRESSES = {
    MCP_HOST: ["93.184.215.10"],
    AUTH_HOST: ["151.101.1.20"],
    EVIL_HOST: ["10.0.0.7"],
}


@dataclass
class _Client:
    client_id: str
    secret: str | None
    method: str
    redirect_uris: list[str]


@dataclass
class _Code:
    client_id: str
    redirect_uri: str
    challenge: str
    resource: str | None
    used: bool = False


@dataclass
class _Grant:
    client_id: str
    current_refresh: str
    spent_refresh: set[str] = field(default_factory=set)
    access: set[str] = field(default_factory=set)
    revoked: bool = False


def _json(status: int, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(
        status,
        content=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **(headers or {})},
    )


def _oauth_error(error: str, status: int = 400) -> httpx.Response:
    return _json(status, {"error": error})


class FakeMcpAuthServer:
    def __init__(
        self,
        *,
        auth_methods: list[str] | None = None,
        www_authenticate_metadata: bool = True,
        protected_resource_at: str = "path",
        s256: bool = True,
        registration: bool = True,
        refuse_registration: bool = False,
        allowed_redirect_prefix: str = "https://mycelium.test/",
        expires_in: int = 3600,
        secret_lifetime: int = 30 * 86400,
        revocation: bool = True,
        refresh_delay: float = 0.0,
        resource_override: str | None = None,
        authorization_server_override: str | None = None,
        resource_metadata_override: str | None = None,
        metadata_overrides: dict[str, str] | None = None,
        token_status: int | None = None,
        revoke_status: int = 200,
    ) -> None:
        self.auth_methods = auth_methods if auth_methods is not None else ["none"]
        self.www_authenticate_metadata = www_authenticate_metadata
        #: Where the protected-resource document is served: "path"
        #: (/.well-known/oauth-protected-resource/mcp), "root", or "none".
        self.protected_resource_at = protected_resource_at
        self.s256 = s256
        self.registration = registration
        self.refuse_registration = refuse_registration
        self.allowed_redirect_prefix = allowed_redirect_prefix
        self.expires_in = expires_in
        self.secret_lifetime = secret_lifetime
        self.revocation = revocation
        self.refresh_delay = refresh_delay
        self.resource_override = resource_override
        self.authorization_server_override = authorization_server_override
        #: What the 401 challenge names instead of the document's own address.
        self.resource_metadata_override = resource_metadata_override
        #: Members of the authorization server's metadata, by name, as the
        #: remote would write them: nothing checks that they are addresses.
        self.metadata_overrides = metadata_overrides or {}
        #: When set, /token answers this status with no body (an outage).
        self.token_status = token_status
        self.revoke_status = revoke_status
        self.clients: dict[str, _Client] = {}
        self.codes: dict[str, _Code] = {}
        self.grants: list[_Grant] = []
        self.refreshes = 0
        self.revoked_tokens: list[str] = []
        self.requests: list[tuple[str, str, str]] = []

    # --- seams --------------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    async def resolver(self, host: str, port: int) -> list[str]:
        if host not in _ADDRESSES:
            raise OSError(f"unknown host {host}")
        return list(_ADDRESSES[host])

    # --- the browser's part ---------------------------------------------------

    def consent(self, authorize_url: str) -> tuple[str, str]:
        """What ``GET /authorize`` and the person's approval do: validate the
        request as the server would, then return ``(code, state)`` as the
        redirect to the callback would carry them. Raises ``AssertionError``
        with the 400 the server would show for an invalid request."""
        parts = urlsplit(authorize_url)
        if parts.hostname != AUTH_HOST or parts.path != "/authorize":
            raise AssertionError(f"not this server's authorization endpoint: {authorize_url}")
        q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        client = self.clients.get(q.get("client_id", ""))
        if client is None or q.get("redirect_uri") not in client.redirect_uris:
            raise AssertionError("400 invalid_request")
        if q.get("response_type") != "code" or q.get("code_challenge_method") != "S256":
            raise AssertionError("400 invalid_request")
        code = secrets.token_urlsafe(16)
        self.codes[code] = _Code(
            client_id=client.client_id,
            redirect_uri=q["redirect_uri"],
            challenge=q["code_challenge"],
            resource=q.get("resource"),
        )
        return code, q["state"]

    def live_grants(self) -> list[_Grant]:
        return [g for g in self.grants if not g.revoked]

    # --- the servers ----------------------------------------------------------

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        port = request.url.port
        if port == 0:
            raise httpx.ConnectError("nothing listens on port 0", request=request)
        if port is not None and not 0 < port < 65536:
            # httpx writes a request for a port no socket has, and its own
            # transport then raises what is not an ``HTTPError``, before a
            # byte leaves. A fake that answered would hide it, so the real
            # one is asked.
            async with httpx.AsyncHTTPTransport(trust_env=False) as real:
                return await real.handle_async_request(request)
        answer = await self._route(request)
        # Served as a stream, as a real transport does: a response built with
        # ``content=`` arrives already read, and the service reads the body as
        # a capped raw stream.
        return httpx.Response(
            answer.status_code, headers=answer.headers, stream=httpx.ByteStream(answer.content)
        )

    async def _route(self, request: httpx.Request) -> httpx.Response:
        host = request.headers.get("host", "")
        path = request.url.path
        self.requests.append((request.method, host, path))
        if host == MCP_HOST:
            return self._mcp(request, path)
        if host == AUTH_HOST:
            return await self._auth(request, path)
        return httpx.Response(404)

    def _mcp(self, request: httpx.Request, path: str) -> httpx.Response:
        prm_url = f"https://{MCP_HOST}/.well-known/oauth-protected-resource/mcp"
        if request.method == "POST" and path == "/mcp":
            challenge = 'Bearer error="invalid_token"'
            if self.www_authenticate_metadata:
                named = self.resource_metadata_override or prm_url
                challenge += f', resource_metadata="{named}"'
            # Bytes, as a server sends them: a header's text outside ASCII is
            # the reader's problem, and httpx refuses to write one from a str.
            return httpx.Response(401, headers={b"WWW-Authenticate": challenge.encode()})
        served = {
            "path": "/.well-known/oauth-protected-resource/mcp",
            "root": "/.well-known/oauth-protected-resource",
        }.get(self.protected_resource_at)
        if request.method == "GET" and served is not None and path == served:
            return _json(
                200,
                {
                    "resource": self.resource_override or SERVER_URL,
                    "authorization_servers": [
                        self.authorization_server_override or f"https://{AUTH_HOST}"
                    ],
                    "scopes_supported": ["files:read"],
                },
            )
        return httpx.Response(404)

    async def _auth(self, request: httpx.Request, path: str) -> httpx.Response:
        base = f"https://{AUTH_HOST}"
        # An issuer with a path has its document under that path (RFC 8414).
        if request.method == "GET" and path.startswith("/.well-known/oauth-authorization-server"):
            meta: dict[str, Any] = {
                "issuer": base,
                "authorization_endpoint": f"{base}/authorize",
                "token_endpoint": f"{base}/token",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "token_endpoint_auth_methods_supported": self.auth_methods,
            }
            if self.s256:
                meta["code_challenge_methods_supported"] = ["S256"]
            if self.registration:
                meta["registration_endpoint"] = f"{base}/register"
            if self.revocation:
                meta["revocation_endpoint"] = f"{base}/revoke"
            return _json(200, {**meta, **self.metadata_overrides})
        if request.method == "POST" and path == "/register":
            return self._register(request)
        if request.method == "POST" and path == "/token":
            return await self._token(request)
        if request.method == "POST" and path == "/revoke":
            return self._revoke(request)
        return httpx.Response(404)

    def _register(self, request: httpx.Request) -> httpx.Response:
        if self.refuse_registration:
            return _oauth_error("access_denied", 403)
        body = json.loads(request.content)
        uris = body.get("redirect_uris") or []
        if not uris or not all(u.startswith(self.allowed_redirect_prefix) for u in uris):
            return _oauth_error("invalid_redirect_uri")
        method = body.get("token_endpoint_auth_method", "client_secret_basic")
        if method not in self.auth_methods:
            return _oauth_error("invalid_client_metadata")
        client = _Client(
            client_id="c_" + secrets.token_urlsafe(12),
            secret=None if method == "none" else "s_" + secrets.token_urlsafe(16),
            method=method,
            redirect_uris=list(uris),
        )
        self.clients[client.client_id] = client
        out: dict[str, Any] = {
            **body,
            "client_id": client.client_id,
            "client_id_issued_at": int(time.time()),
        }
        if client.secret:
            out["client_secret"] = client.secret
            out["client_secret_expires_at"] = int(time.time()) + self.secret_lifetime
        return _json(201, out)

    def _authenticate_client(self, request: httpx.Request, form: dict[str, str]) -> _Client | None:
        header = request.headers.get("authorization", "")
        if header.lower().startswith("basic "):
            raw = base64.b64decode(header[6:]).decode()
            cid, _, secret = raw.partition(":")
            client = self.clients.get(unquote(cid))
            ok = client is not None and client.method == "client_secret_basic"
            return (
                client if ok and client is not None and client.secret == unquote(secret) else None
            )
        client = self.clients.get(form.get("client_id", ""))
        if client is None:
            return None
        if client.method == "none":
            return client if "client_secret" not in form else None
        if client.method == "client_secret_post":
            return client if form.get("client_secret") == client.secret else None
        return None

    def _issue(self, grant: _Grant) -> httpx.Response:
        access = "at_" + secrets.token_urlsafe(16)
        grant.access.add(access)
        return _json(
            200,
            {
                "access_token": access,
                "token_type": "Bearer",
                "expires_in": self.expires_in,
                "refresh_token": grant.current_refresh,
            },
        )

    async def _token(self, request: httpx.Request) -> httpx.Response:
        if self.token_status is not None:
            return httpx.Response(self.token_status)
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        client = self._authenticate_client(request, form)
        if client is None:
            return _oauth_error("invalid_client", 401)
        if form.get("grant_type") == "authorization_code":
            code = self.codes.get(form.get("code", ""))
            if code is None or code.used or code.client_id != client.client_id:
                return _oauth_error("invalid_grant")
            code.used = True
            if form.get("redirect_uri") != code.redirect_uri:
                return _oauth_error("invalid_grant")
            verifier = form.get("code_verifier", "")
            digest = hashlib.sha256(verifier.encode()).digest()
            expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            if expected != code.challenge:
                return _oauth_error("invalid_grant")
            grant = _Grant(
                client_id=client.client_id, current_refresh="rt_" + secrets.token_urlsafe(16)
            )
            self.grants.append(grant)
            return self._issue(grant)
        if form.get("grant_type") == "refresh_token":
            presented = form.get("refresh_token", "")
            if self.refresh_delay:
                await asyncio.sleep(self.refresh_delay)
            for grant in self.grants:
                if grant.client_id != client.client_id:
                    continue
                if presented in grant.spent_refresh:
                    # Reuse of a rotated token: the grant is treated as stolen.
                    grant.revoked = True
                    return _oauth_error("invalid_grant")
                if presented == grant.current_refresh:
                    if grant.revoked:
                        return _oauth_error("invalid_grant")
                    self.refreshes += 1
                    grant.spent_refresh.add(presented)
                    grant.current_refresh = "rt_" + secrets.token_urlsafe(16)
                    return self._issue(grant)
            return _oauth_error("invalid_grant")
        return _oauth_error("unsupported_grant_type")

    def _revoke(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if self._authenticate_client(request, form) is None:
            return _oauth_error("invalid_client", 401)
        if self.revoke_status != 200:
            return httpx.Response(self.revoke_status)
        token = form.get("token", "")
        self.revoked_tokens.append(token)
        for grant in self.grants:
            if token == grant.current_refresh or token in grant.access:
                grant.revoked = True
        return httpx.Response(200)


__all__ = ["AUTH_HOST", "EVIL_HOST", "MCP_HOST", "SERVER_URL", "FakeMcpAuthServer"]
