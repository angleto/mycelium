"""Thin HTTP client wrapped around ``httpx`` with Mycelium-specific defaults.

Single-threaded synchronous client. The CLI does one logical call per
command, so async buys us nothing and complicates ergonomics
(KeyboardInterrupt, $EDITOR shell-outs, sox subprocess).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import httpx

from mycelium_cli import __version__, redact
from mycelium_cli.config import config_path
from mycelium_cli.credentials import Credential


class CLIError(RuntimeError):
    """User-facing error: rendered without a traceback at the top level.

    ``status`` is the HTTP status of the answer it tells, None when it tells
    none."""

    def __init__(self, message: str, *, hint: str | None = None, status: int | None = None) -> None:
        super().__init__(message)
        self.hint = hint
        self.status = status


class AuthRequired(CLIError):
    pass


class MfaRequired(CLIError):
    pass


class Unreachable(CLIError):
    """The server gave no answer at all, so nothing about it is known."""


def refuses_credential(exc: CLIError) -> bool:
    """Whether the server read the credential and said no: 401 is the token,
    403 the workspace, 422 a stored credential that names none. A server that
    errs, is busy or has no such route says nothing about it."""
    return isinstance(exc, AuthRequired) or exc.status in (403, 422)


#: The header that names the working session a write is made as
#: (docs/adr/0115), the REST form of the MCP ``worker_id`` argument.
WORKER_HEADER = "X-Mycelium-Worker"
#: The header an executor's step key travels in (docs/executor-contract.md),
#: the one a create's own key uses.
STEP_KEY_HEADER = "Idempotency-Key"
_READS = frozenset({"GET", "HEAD", "OPTIONS"})
#: The refusals that are about the token itself. A 401 can also be about what
#: the request says, a wrong password: that one is never sent again. The page
#: has the same codes, and api/tests/test_token_refusals.py holds both to the
#: server's.
_TOKEN_REFUSED = frozenset({"auth.token_invalid", "auth.token_revoked", "auth.token_no_sub"})

#: What a header can carry: printable ASCII that does not end in a space.
_HEADER_VALUE = re.compile(r"[\x20-\x7e]*[\x21-\x7e]")
#: How much of a refusal is shown: a proxy answers with a whole page.
_REFUSAL_CHARS = 300


def address(base_url: str | httpx.URL) -> str:
    """The server's address as it may be shown, without the query a URL can
    carry; Unreachable when it is not the address of a web server, or has an
    ``@`` in it.

    An ``@`` closes a user and a password, and no address with those in it
    can work: httpx signs the request with them in place of the token, seen
    on 0.28.1 as ``Basic`` where ``Bearer`` was set. Nor does it always say
    which server it is: ``http://me:12/rest@host/api`` is the server ``me``,
    port 12, and a path with the rest of the password in it. So it is
    refused, neither shown nor sent a token."""
    try:
        url = httpx.URL(base_url)
    except httpx.InvalidURL:
        url = httpx.URL("")
    if "@" in str(base_url):
        raise Unreachable(
            "base_url has an @ in it, and a server is not reached with a user or a password "
            "in its address: the CLI signs in with its token",
            hint=f"in {config_path()} take out the user and the password, all that is between "
            "the :// and the @; an @ that belongs to the path is written %40",
        )
    if url.scheme not in ("http", "https") or not url.host:
        raise Unreachable(
            "base_url is not the address of a server",
            hint=f"write the API's address in {config_path()}: "
            "it starts with https:// and ends in /api",
        )
    return str(url.copy_with(query=None, fragment=None)).rstrip("/")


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
    #: How a person's session gives another access token for the one the
    #: server refused; None for a token that has no other.
    renew: Callable[[str], str] | None = None

    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        if request.method not in _READS:
            if self.worker:
                request.headers[WORKER_HEADER] = self.worker
            if self.step_key:
                self._key(request, self.step_key)
        resp = super().send(request, **kwargs)
        if self.renew is None or resp.status_code != 401:
            return resp
        resp.read()
        refused = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if error_code(resp) not in _TOKEN_REFUSED or not refused:
            return resp
        # The server turned the token down before the request did anything,
        # so sending it again is its first time.
        fresh = self.renew(refused)
        if fresh == refused:
            return resp
        self.headers["Authorization"] = request.headers["Authorization"] = f"Bearer {fresh}"
        try:
            return super().send(request, **kwargs)
        except httpx.StreamConsumed:
            return resp  # an upload read as it went cannot be sent twice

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
    """The one place a client is made, so the one place that says what no
    request can be made of. Left to httpx, both end in a traceback or in an
    error whose text quotes the header, token included."""
    address(base_url)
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
    if not all(_HEADER_VALUE.fullmatch(v) for v in headers.values()):
        raise AuthRequired(
            "the stored credential holds a character that no request can carry",
            hint="Run: mycelium auth login",
        )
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
        raise MfaRequired(msg, status=resp.status_code)
    if resp.status_code == 401:
        raise AuthRequired(msg, hint="Run: mycelium auth login", status=resp.status_code)
    # A 403 is not a login problem: the credential is valid and the server
    # refused this act to it. Logging in again stores the same kind of token
    # and gets the same answer, so the hint would send the user in a circle.
    # The server's message says why (an act reserved to a person, a scope,
    # a role) and where to go instead.
    raise CLIError(msg, status=resp.status_code)


def _kinds(exc: BaseException) -> str:
    """What failed and what caused it, by name and never by text: httpx
    quotes in the text the header it could not send. The names tell a refused
    connection from a name that does not resolve and from a bad certificate."""
    names: list[str] = []
    cause: BaseException | None = exc
    while cause is not None:
        names.append(type(cause).__name__)
        cause = cause.__cause__
    return ", ".join(dict.fromkeys(names))


def read_object(client: httpx.Client, path: str) -> dict[str, Any]:
    """The JSON object ``path`` answers, or the CLIError that says why there
    is none. The web app answers its page, with a 200, at any address that is
    not the API's, so an answer that is no object is refused here.

    What it raises can be shown: it holds no credential, neither the
    client's nor one in the address."""
    try:
        resp = client.get(path)
    except (httpx.HTTPError, UnicodeError) as exc:  # the second for a name DNS cannot hold
        raise Unreachable(f"{address(client.base_url)} did not answer ({_kinds(exc)})") from exc
    try:
        raise_for_response(resp)
    except CLIError as exc:
        # The server's words, or a proxy's, which may quote the request back.
        sent = resp.request.headers.get("Authorization", "").rpartition(" ")[2]
        # It may quote it in part, which its shape tells.
        said = str(exc).replace(sent, redact.MARK) if sent else str(exc)
        exc.args = (redact.redact(said)[:_REFUSAL_CHARS],)
        raise
    body = _body(resp)
    if not isinstance(body, dict):
        raise CLIError(
            f"{address(client.base_url)} answers, but not as Mycelium's API",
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
