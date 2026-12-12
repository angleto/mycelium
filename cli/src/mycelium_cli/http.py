"""Thin HTTP client wrapped around ``httpx`` with Mycelium-specific defaults.

Single-threaded synchronous client. The CLI does one logical call per
command, so async buys us nothing and complicates ergonomics
(KeyboardInterrupt, $EDITOR shell-outs, sox subprocess).
"""

from __future__ import annotations

import datetime as dt
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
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


#: The header that names the working session a write is made as
#: (docs/adr/0115), the REST form of the MCP ``worker_id`` argument.
WORKER_HEADER = "X-Mycelium-Worker"
_READS = frozenset({"GET", "HEAD", "OPTIONS"})


#: The header a request carries the id of the step-up its person approved
#: (docs/adr/0112): the server runs that request once if it is the act the
#: passkey signed, byte for byte.
STEP_UP_HEADER = "X-Mycelium-Step-Up"
STEP_UP_REQUIRED = "step_up.required"

#: How long past the act's expiry the CLI keeps asking before it stops on its
#: own. The server's ``expired`` is the answer that ends the wait; this only
#: bounds it when that answer never comes, with room for a clock that differs
#: from the server's.
_STEP_UP_GRACE = dt.timedelta(seconds=60)


class StepUpNotApproved(CLIError):
    """A held act the person did not approve: expired, spent elsewhere, or
    the wait was interrupted. The act did not run."""


@dataclass(frozen=True, slots=True)
class HeldAct:
    """What a ``step_up.required`` refusal says about the act it held."""

    id: str
    approve_url: str
    expires_at: dt.datetime


class Client(httpx.Client):
    """An ``httpx.Client`` that names this shell's worker on every write,
    and carries a write the server holds for the person's passkey through
    to its one run.

    The worker goes on writes only: the server validates a worker it is
    given, and a shell whose variable outlived its worker (closed by hand,
    or by the server once idle) would otherwise be refused every read too,
    the read that would show it which workers are open included.

    The step-up is handled here, where every request of every command goes
    out, rather than per command: a reserved act can sit behind any write
    (docs/adr/0112), and one site means none of them is missed."""

    worker: str | None = None
    #: Seconds between two reads of a held act's status.
    step_up_poll: float = 2.0

    def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        if request.method in _READS:
            return super().send(request, **kwargs)
        if self.worker:
            request.headers[WORKER_HEADER] = self.worker
        # The body is read into memory before the first send, so the request
        # sent again after the approval is the same bytes the server held,
        # not a second read of a file that may have changed meanwhile, and so
        # an upload streamed from a file can be sent twice at all. The cost is
        # every write's body held in memory once, before the server says
        # whether it holds it: an attachment up to the server's buffered cap
        # (10 MiB by default, at most 100 MiB), the only large body this CLI
        # sends. Buffering only after a refusal was rejected: the stream is
        # spent by then, and a second read of the file is not the act held.
        request.read()
        response = super().send(request, **kwargs)
        if STEP_UP_HEADER in request.headers:
            # Sent with an approval already: whatever comes back is the
            # answer. Never a second wait, so a refusal cannot loop.
            return response
        held = held_act(response)
        if held is None:
            return response
        response.close()
        self._await_approval(held)
        return super().send(_with_approval(request, held.id), **kwargs)

    def _await_approval(self, held: HeldAct) -> None:
        """Show the person where to approve the act, and return once it is
        approved; raise :class:`StepUpNotApproved` otherwise."""
        local = held.expires_at.astimezone().strftime("%H:%M")
        print(
            "This act is reserved to you and needs your passkey. "
            f"Approve it at: {held.approve_url}  (expires {local})",
            file=sys.stderr,
            flush=True,
        )
        print("Waiting for the approval (Ctrl-C to give up)...", file=sys.stderr, flush=True)
        deadline = held.expires_at + _STEP_UP_GRACE
        try:
            while True:
                status = self._step_up_status(held.id)
                if status == "approved":
                    return
                if status == "expired":
                    raise StepUpNotApproved(
                        f"not run: act {held.id} expired before your passkey approved it",
                        hint="run the command again for a new link",
                    )
                if status == "used":
                    raise StepUpNotApproved(
                        f"not run here: the approval of act {held.id} was spent by another request",
                        hint="check whether the act was done before running it again",
                    )
                if status != "waiting" and status is not None:
                    raise StepUpNotApproved(
                        f"not run: act {held.id} is in a state this CLI does not know ({status!r})",
                        hint="upgrade the CLI",
                    )
                if dt.datetime.now(dt.UTC) > deadline:
                    raise StepUpNotApproved(
                        f"not run: act {held.id} was not approved before it expired",
                        hint="run the command again for a new link",
                    )
                time.sleep(self.step_up_poll)
        except KeyboardInterrupt:
            raise StepUpNotApproved(
                f"not sent: you stopped waiting for the approval of act {held.id}",
            ) from None

    def _step_up_status(self, step_up_id: str) -> str | None:
        """The act's status, or None when the server could not be reached
        this time: a wait of minutes outlives a dropped connection, and the
        next tick asks again until the deadline."""
        try:
            resp = self.get(f"/step-up/{step_up_id}")
        except httpx.TransportError:
            return None
        raise_for_response(resp)
        body = resp.json()
        status = body.get("status") if isinstance(body, dict) else None
        return str(status) if status is not None else ""


def _with_approval(request: httpx.Request, step_up_id: str) -> httpx.Request:
    """The request the server held, as a new request carrying its approval:
    same method, URL with its query, headers (the workspace, role and admin
    mode among them) and body bytes. The framing headers are left for httpx
    to set from the buffered body, which is all of it now."""
    headers = request.headers.copy()
    headers.pop("transfer-encoding", None)
    headers.pop("content-length", None)
    headers[STEP_UP_HEADER] = step_up_id
    return httpx.Request(
        request.method,
        request.url,
        headers=headers,
        content=request.content,
        extensions=request.extensions,
    )


def held_act(response: httpx.Response) -> HeldAct | None:
    """The act a ``step_up.required`` refusal held, or None for any other
    answer (which the caller renders as it always has)."""
    if response.status_code != 403:
        return None
    response.read()
    try:
        body: Any = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict) or body.get("code") != STEP_UP_REQUIRED:
        return None
    params = body.get("params")
    if not isinstance(params, dict):
        return None
    step_up_id = _opt(params.get("step_up_id"))
    url = _opt(params.get("approve_url"))
    raw_expiry = _opt(params.get("expires_at"))
    if step_up_id is None or url is None or raw_expiry is None:
        return None
    try:
        expires_at = dt.datetime.fromisoformat(raw_expiry)
    except ValueError:
        return None
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=dt.UTC)
    return HeldAct(id=step_up_id, approve_url=url, expires_at=expires_at)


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
def anon_client(base_url: str) -> Iterator[httpx.Client]:
    """Used for /auth/login (no token yet)."""
    client = _build_client(base_url)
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
    try:
        body: Any = resp.json()
    except ValueError:
        body = None
    code: str | None = None
    message: str | None = None
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, dict):
            code = _opt(detail.get("code"))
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
        code = code or _opt(body.get("code"))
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


def _opt(v: Any) -> str | None:
    return str(v) if isinstance(v, str) and v else None
