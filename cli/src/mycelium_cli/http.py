"""Thin HTTP client wrapped around ``httpx`` with Mycelium-specific defaults.

Single-threaded synchronous client. The CLI does one logical call per
command, so async buys us nothing and complicates ergonomics
(KeyboardInterrupt, $EDITOR shell-outs, sox subprocess).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx

from mycelium_cli import __version__
from mycelium_cli.credentials import Credential


class CLIError(RuntimeError):
    """User-facing error: rendered without a traceback at the top level."""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


class AuthRequired(CLIError):
    pass


class MfaRequired(CLIError):
    pass


class Unreachable(CLIError):
    """The server gave no answer at all, so nothing about it is known."""


#: The header that names the working session a write is made as
#: (docs/adr/0115), the REST form of the MCP ``worker_id`` argument.
WORKER_HEADER = "X-Mycelium-Worker"
#: The header an executor's step key travels in (docs/executor-contract.md),
#: the one a create's own key uses.
STEP_KEY_HEADER = "Idempotency-Key"
_READS = frozenset({"GET", "HEAD", "OPTIONS"})


class Client(httpx.Client):
    """An ``httpx.Client`` that names this shell's worker on every write.

    On writes only: the server validates a worker it is given, and a shell
    whose variable outlived its worker (closed by hand, or by the server
    once idle) would otherwise be refused every read too, the read that
    would show it which workers are open included."""

    worker: str | None = None
    #: An executor's step key for the one write of this command
    #: (``mycelium --step-key``). A step key names one call: a second,
    #: different write of the same command is refused before it is sent,
    #: rather than refused by the server as another body under the key
    #: after the first applied. The same write sent again (a resend of an
    #: unknown outcome) is the same call and carries it again.
    step_key: str | None = None
    _keyed: tuple[str, str, bytes | None] | None = None

    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        if request.method not in _READS:
            if self.worker:
                request.headers[WORKER_HEADER] = self.worker
            if self.step_key:
                self._key(request, self.step_key)
        return super().send(request, **kwargs)

    def _key(self, request: httpx.Request, key: str) -> None:
        own = request.headers.get(STEP_KEY_HEADER)
        if own is not None and own != key:
            raise CLIError(
                "this write carries --idempotency-key and --step-key with different values",
                hint="pass one of them",
            )
        try:
            content: bytes | None = request.content
        except httpx.RequestNotRead:
            content = None  # a streamed upload: told apart by method and URL
        call = (request.method, str(request.url), content)
        if self._keyed is not None and self._keyed != call:
            raise CLIError(
                "--step-key names one call, and this command makes a second write",
                hint="run the writes as separate commands, each with its own step key",
            )
        self._keyed = call
        request.headers[STEP_KEY_HEADER] = key


def _build_client(
    base_url: str,
    *,
    bearer: str | None = None,
    workspace_id: str | None = None,
    role: str | None = None,
    admin_mode: bool = False,
    timeout: float = 30.0,
) -> Client:
    headers: dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": f"mycelium-cli/{__version__}",
    }
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    if workspace_id:
        headers["X-Workspace-Id"] = workspace_id
    if role:
        headers["X-Workspace-Role"] = role
    if admin_mode:
        headers["X-Admin-Mode"] = "1"
    return Client(
        base_url=base_url.rstrip("/"),
        headers=headers,
        timeout=timeout,
        follow_redirects=False,
    )


@contextmanager
def anon_client(base_url: str, *, timeout: float = 30.0) -> Iterator[httpx.Client]:
    """Used for /auth/login (no token yet)."""
    client = _build_client(base_url, timeout=timeout)
    try:
        yield client
    finally:
        client.close()


@contextmanager
def jwt_client(base_url: str, jwt: str) -> Iterator[httpx.Client]:
    """Used between /auth/login and /agent-tokens during login flow."""
    client = _build_client(base_url, bearer=jwt)
    try:
        yield client
    finally:
        client.close()


@contextmanager
def authed_client(
    base_url: str,
    cred: Credential,
    *,
    role: str | None = None,
    admin_mode: bool = False,
    timeout: float | None = None,
) -> Iterator[Client]:
    """The default client for all post-login commands."""
    client = _build_client(
        base_url,
        bearer=cred.token,
        workspace_id=cred.workspace_id,
        role=role,
        admin_mode=admin_mode,
        **({"timeout": timeout} if timeout is not None else {}),
    )
    try:
        yield client
    finally:
        client.close()


def raise_for_response(resp: httpx.Response) -> None:
    """Translate the API's error envelope into a CLIError with i18n code.

    Mycelium's error contract surfaces ``{"detail": {"code": "...",
    "message": "..."}}`` (i18n MessageCode). On unexpected payloads we
    fall back to the raw text so the user still sees something useful.
    """
    if resp.is_success:
        return
    body = _body(resp)
    code = error_code(resp)
    message: str | None = None
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, dict):
            message = _opt(detail.get("message"))
        elif isinstance(detail, list):
            # Pydantic 422 envelope: list of {loc, msg, type, ...}. We
            # drop the leading "body" segment from loc (always there on
            # FastAPI body validation) and join the remaining path so
            # the user sees ``title: Field required`` instead of a wall
            # of JSON.
            parts: list[str] = []
            for item in detail:
                if not isinstance(item, dict):
                    continue
                raw_loc = item.get("loc") or []
                loc = ".".join(
                    str(x) for x in (raw_loc[1:] if raw_loc and raw_loc[0] == "body" else raw_loc)
                )
                msg = str(item.get("msg") or "invalid")
                parts.append(f"{loc}: {msg}" if loc else msg)
            message = "; ".join(parts) or None
        elif isinstance(detail, str):
            message = detail
        message = message or _opt(body.get("message"))
    text = message or (resp.text.strip() if resp.text else "")
    label = f"{resp.status_code}"
    if code:
        label = f"{resp.status_code} {code}"
    msg = f"{label}: {text}" if text else label
    if code == "auth.mfa_required":
        raise MfaRequired(msg)
    if resp.status_code == 401:
        raise AuthRequired(msg, hint="Run: mycelium auth login")
    # A 403 is not a login problem: the credential is valid and the server
    # refused this act to it. Logging in again stores the same kind of token
    # and gets the same answer, so the hint would send the user in a circle.
    # The server's message says why (an act reserved to a person, a scope,
    # a role) and where to go instead.
    raise CLIError(msg)


def read_object(client: httpx.Client, path: str) -> dict[str, Any]:
    """The JSON object ``path`` answers, or the CLIError that says why there
    is none. The web app answers its page, with a 200, at any address that is
    not the API's, so an answer that is no object is refused here."""
    try:
        resp = client.get(path)
    except httpx.HTTPError as exc:
        raise Unreachable(
            f"{client.base_url} did not answer ({type(exc).__name__}: {exc})"
        ) from exc
    raise_for_response(resp)
    body = _body(resp)
    if not isinstance(body, dict):
        raise CLIError(
            f"{client.base_url} answers, but not as Mycelium's API",
            hint="the profile's base_url is the API's address, which ends in /api",
        )
    return body


def error_code(resp: httpx.Response) -> str | None:
    """The MessageCode of a refused answer, wherever the API put it: top
    level (``{"code": ..., "detail": "<text>"}``, the domain error envelope)
    or inside ``detail`` (``{"detail": {"code": ...}}``). The one place an
    error body is read for its code, so no caller parses it a second way."""
    body = _body(resp)
    if not isinstance(body, dict):
        return None
    detail = body.get("detail")
    if isinstance(detail, dict) and _opt(detail.get("code")):
        return _opt(detail.get("code"))
    return _opt(body.get("code"))


def _body(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return None


def _opt(v: Any) -> str | None:
    return str(v) if isinstance(v, str) and v else None
