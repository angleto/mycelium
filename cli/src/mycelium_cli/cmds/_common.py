"""Shared command helpers: client construction, resolvers, response decode."""

from __future__ import annotations

import contextlib
import mimetypes
import os
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import typer

from mycelium_cli import device_tokens, terminal
from mycelium_cli.config import Profile, load_config
from mycelium_cli.credentials import Credential, assert_secure, credentials_path, load_credential
from mycelium_cli.http import (
    AuthRequired,
    Client,
    CLIError,
    MfaRequired,
    anon_client,
    authed_client,
    jwt_client,
    raise_for_response,
)
from mycelium_cli.ui import info, plain

#: The shell variable holding this shell's worker (``mycelium worker open``).
WORKER_ENV_VAR = "MYCELIUM_WORKER"

#: The step key given to this invocation (``mycelium --step-key``), for its
#: write; set by the root command before any subcommand runs.
_step_key: str | None = None


def set_step_key(key: str | None) -> None:
    global _step_key
    _step_key = key or None


def active_profile() -> tuple[str, Profile, Credential]:
    cfg = load_config()
    name = cfg.current_profile
    prof = cfg.profiles.get(name, Profile())
    assert_secure(credentials_path())
    cred = load_credential(name)
    if cred is None:
        raise CLIError(
            f"profile '{name}' is not logged in.",
            hint="Run: mycelium auth login",
        )
    return name, prof, cred


@contextmanager
def client(
    *,
    role: str | None = None,
    admin_mode: bool = False,
    timeout: float | None = None,
    as_worker: bool = True,
) -> Iterator[Client]:
    """``timeout`` shortens the default for a caller that must not wait: an
    agent host's hook runs while the person works.

    Writes name this shell's worker (``$MYCELIUM_WORKER``) unless the shell
    acts as the person, whose writes are their own, or ``as_worker`` is off:
    the ``worker`` commands, whose subject is a worker rather than the
    session acting. A command given ``--worker`` sets ``c.worker`` to it."""
    name, prof, cred = active_profile()
    person = _unlocked_credential(name)
    if person is not None:
        base_url, cred, renew = person
    else:
        base_url, renew = prof.base_url, None
    with authed_client(base_url, cred, role=role, admin_mode=admin_mode, timeout=timeout) as c:
        if person is None and as_worker:
            c.worker = (os.environ.get(WORKER_ENV_VAR) or "").strip() or None
        c.step_key = _step_key
        c.renew = renew
        yield c


def acts_as_person() -> bool:
    """Whether a command in this shell acts as the person (docs/adr/0084).
    Asked after :func:`client` has opened, which forgets a session the
    server ended, so the two never disagree."""
    return terminal.current(active_profile()[0]) is not None


def _unlocked_credential(
    profile: str,
) -> tuple[str, Credential, Callable[[str], str]] | None:
    """The person's session this shell was unlocked with (docs/adr/0084),
    when the command was typed in that shell, and how it renews a token the
    server refuses; None otherwise, and the command acts with the agent
    token."""
    found = terminal.current(profile)
    if found is None:
        return None
    path, u = found
    token = terminal.access(path, u)
    if token is None:
        return None

    def renew(refused: str) -> str:
        fresh = terminal.access(path, u, refused=refused)
        if fresh is None:
            raise AuthRequired(
                "the command was refused with the session that ended",
                hint="Run: mycelium auth unlock",
                status=401,
            )
        return fresh

    cred = Credential(token=token, email=u.email, workspace_id=u.workspace_id)
    return u.base_url, cred, renew


def login_session(
    base_url: str, *, email: str, password: str, terminal: bool = False
) -> dict[str, Any]:
    """Trade a person's password for a session (``token``, ``refresh_token``
    and, for a terminal's, ``ends_at``), asking for the TOTP code only if the
    server demands it. Prompts go to stderr so ``--json`` output stays
    parseable."""
    creds: dict[str, Any] = {"email": email, "password": password, "terminal": terminal}
    known = device_tokens.get(base_url, email)
    if known is not None:
        creds["device_token"] = known
    with anon_client(base_url) as c:
        try:
            resp = c.post("/auth/login", json=creds)
            raise_for_response(resp)
            return _remember_device(base_url, email, dict(resp.json()))
        except MfaRequired:
            pass
        # MFA flow: combined endpoint, no separate "challenge".
        code = typer.prompt("TOTP code", hide_input=False, err=True).strip()
        resp = c.post("/auth/login-mfa", json={**creds, "totp_code": code})
        raise_for_response(resp)
        return _remember_device(base_url, email, dict(resp.json()))


def _remember_device(base_url: str, email: str, body: dict[str, Any]) -> dict[str, Any]:
    """Keep the device token a login handed out (docs/adr/0128), so this
    machine's next login to the address is counted apart from its failures."""
    token = body.get("device_token")
    if isinstance(token, str) and token:
        device_tokens.put(base_url, email, token)
    return body


def login_jwt(base_url: str, *, email: str, password: str) -> str:
    """The access token of a person's session, for the commands that need
    one only for the call they make."""
    return str(login_session(base_url, email=email, password=password)["token"])


@contextmanager
def person_client(*, role: str | None = None) -> Iterator[httpx.Client]:
    """A client authenticated as the PERSON, for the commands reserved to one.

    The token ``mycelium auth login`` stores is an agent credential: every
    agent session on this machine can read the file it lives in, so the server
    refuses it the routes reserved to a person (account, MFA, workspaces,
    credentials). Those commands ask for the password here, run on the session
    it opens, and close that session on the way out, failure included.

    No flag or environment variable supplies the password, on purpose: a
    password that can be set once and read later is one every agent session
    can read too, which is the hole this closes."""
    name, prof, cred = active_profile()
    person = _unlocked_credential(name)
    if person is not None:
        # This shell is already the person's: no password to ask, and the
        # session is not this command's to end.
        with authed_client(person[0], person[1], role=role) as c:
            c.renew = person[2]
            yield c
        return
    email = cred.email or typer.prompt("Email", err=True)
    password = typer.prompt(f"Password for {email}", hide_input=True, err=True)
    jwt = login_jwt(prof.base_url, email=email, password=password)
    with jwt_client(prof.base_url, jwt) as c:
        if cred.workspace_id:
            c.headers["X-Workspace-Id"] = cred.workspace_id
        if role:
            c.headers["X-Workspace-Role"] = role
        try:
            yield c
        finally:
            # Best effort: the session dies with its TTL anyway, and a failed
            # logout must not mask the command's own outcome.
            with contextlib.suppress(httpx.HTTPError):
                c.post("/auth/logout")


def short_id(uid: str | None) -> str:
    if not uid:
        return ""
    return str(uid).split("-")[0]


def upload_attachments(
    c: httpx.Client, *, collection: str, parent_id: str, paths: list[Path]
) -> list[dict[str, Any]]:
    """Upload each file to ``/<collection>/<parent_id>/attachments`` in order
    and return the server's attachment JSON for each.

    The paste-ready ``markdown_ref`` comes from the server, which builds it in
    one place for every surface. Until 2026-11-22 the CLI rebuilt it from the
    id, filename and mime type with a copy of the escaping rule, kept in step
    by a comment asking whoever changed one copy to change the others.

    Stops at the first failure and raises with the files already uploaded
    named, so a retry knows what not to send twice; uploads are not
    idempotent, and resending a file that landed would attach it twice."""
    done: list[dict[str, Any]] = []
    for path in paths:
        try:
            with path.open("rb") as fh:
                mime = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
                files = {"file": (path.name, fh, mime)}
                res = get_json(c.post(f"/{collection}/{parent_id}/attachments", files=files))
        except CLIError as exc:
            landed = ", ".join(str(d.get("filename")) for d in done) or "none"
            raise CLIError(
                f"upload of '{path.name}' failed: {exc}", hint=f"already uploaded: {landed}"
            ) from exc
        if not isinstance(res, dict) or "markdown_ref" not in res:
            raise CLIError(
                "the server did not return markdown_ref for the upload",
                hint="the server predates this CLI; upgrade the server",
            )
        done.append(res)
    return done


def get_json(resp: httpx.Response) -> Any:
    raise_for_response(resp)
    return resp.json()


#: How many times a create is sent before the CLI gives up, and the pause
#: before each resend. Three sends at the client's 30 s timeout bound a
#: create at about a minute and a half, which is long enough to ride out a
#: restarting pod and short enough that a person is still watching.
CREATE_ATTEMPTS = 3
CREATE_BACKOFF_S = (1.0, 2.0)

#: Answers after which the create may or may not have landed, so resending it
#: under the same key is the only way to find out: a gateway that lost the
#: upstream. A 409 is resent only when it is the in-flight sibling's
#: (``idempotency.in_progress``); the same key with another body is a 422.
_GATEWAY_STATUSES = frozenset({502, 503, 504})

#: The header the server claims a create under (services/idempotency).
IDEMPOTENCY_HEADER = "Idempotency-Key"


#: Help of every create command's ``--idempotency-key``.
IDEMPOTENCY_HELP = (
    "Key the server claims this create under: re-running the command with the same "
    "key returns the first result instead of a duplicate. Default: a fresh key per "
    "run, reused on the CLI's own resends."
)


def post_create(
    c: httpx.Client, path: str, *, json: dict[str, Any], idempotency_key: str | None = None
) -> Any:
    """POST a create under an idempotency key, resending it when the outcome
    is unknown.

    A create that timed out may have landed. Without a key the only safe
    answer is "go and look"; with one, the same request is sent again and
    the server answers with the object the first send made, if it made one.
    The key is generated once per run, so the resends of one run are one
    create; ``idempotency_key`` lets a caller that re-runs the command (a
    script, an agent) make the runs one create too."""
    key = idempotency_key or (c.step_key if isinstance(c, Client) else None) or uuid.uuid4().hex
    headers = {IDEMPOTENCY_HEADER: key}
    # The last thing that left the outcome unknown: a send that never got an
    # answer, or an answer that does not say whether the create landed.
    lost: httpx.TransportError | None = None
    unsettled: httpx.Response | None = None
    for attempt in range(CREATE_ATTEMPTS):
        if attempt:
            time.sleep(CREATE_BACKOFF_S[attempt - 1])
        try:
            resp = c.post(path, json=json, headers=headers)
        except httpx.TransportError as exc:
            lost, unsettled = exc, None
            continue
        if resp.status_code in _GATEWAY_STATUSES or _is_in_progress(resp):
            lost, unsettled = None, resp
            continue
        return get_json(resp)
    hint = f"re-run with --idempotency-key {key} to get the first result, not a second one"
    if unsettled is not None:
        try:
            raise_for_response(unsettled)
        except CLIError as exc:
            raise CLIError(str(exc), hint=hint) from exc
    raise CLIError(f"the create's outcome is unknown: {lost}", hint=hint) from lost


def print_similar(created: dict[str, Any]) -> None:
    """What the server says the item just created resembles, one per line.
    Nothing when there is none, or when nothing was compared."""
    found = created.get("similar_existing")
    if not found:
        return
    info("Nearest that already exist (if one is the same, go on there):")
    for row in found:
        state = f" [{row['state']}]" if row.get("state") else ""
        info(plain(f"  {short_id(row['id'])}  {row['title']}{state}"))


def _is_in_progress(resp: httpx.Response) -> bool:
    if resp.status_code != 409:
        return False
    try:
        body = resp.json()
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    detail = body.get("detail")
    code = detail.get("code") if isinstance(detail, dict) else body.get("code")
    return code == "idempotency.in_progress"


#: The largest page a paged list serves (``limit`` le=200 on ``/notes``).
PAGE_MAX = 200

#: Kinds the server resolves by prefix itself (``GET /lookup/{prefix}``,
#: docs/adr/0038), over every row the caller may see rather than one page.
_LOOKUP_KINDS = frozenset({"task", "note"})


def list_rows(
    c: httpx.Client,
    endpoint: str,
    *,
    params: dict[str, str] | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """The rows of a list endpoint, whatever shape it answers in.

    Some lists answer a plain JSON array. A paged one (``/notes``) answers
    ``{"items": [...], "next_cursor": ...}`` and is followed cursor by
    cursor until ``limit`` rows are read or the last page is reached. The
    CLI used to index the answer as an array, and ``note list`` crashed the
    day ``/notes`` became paged.
    """
    query = dict(params or {})
    rows: list[dict[str, Any]] = []
    while True:
        if limit is not None:
            query["limit"] = str(min(limit - len(rows), PAGE_MAX))
        payload = get_json(c.get(endpoint, params=query))
        if isinstance(payload, list):
            rows.extend(payload)
            break
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise CLIError(f"unexpected listing payload at {endpoint}")
        rows.extend(payload["items"])
        cursor = payload.get("next_cursor")
        if not cursor or (limit is not None and len(rows) >= limit):
            break
        query["cursor"] = str(cursor)
    return rows if limit is None else rows[:limit]


def resolve_id(c: httpx.Client, partial: str, *, endpoint: str, kind: str) -> str:
    """Accept either a full UUID or a unique short prefix.

    A task or a note is resolved by the server's prefix lookup, archived
    rows included, so an old one is found however many came after it. Any
    other kind is matched against its list endpoint (``endpoint``), read
    whole. ``kind`` is the human label used in error messages.
    """
    if len(partial) >= 32:
        return partial
    if kind in _LOOKUP_KINDS:
        found = get_json(
            c.get(
                f"/lookup/{partial}",
                params={"kinds": kind, "include_archived": "true", "limit": "2"},
            )
        )
        ids = [str(m["id"]) for m in found.get("matches", []) if m.get("kind") == kind]
    else:
        rows = list_rows(c, endpoint, params={"include_archived": "true"})
        ids = [str(r["id"]) for r in rows if str(r.get("id", "")).startswith(partial)]
    if len(ids) == 1:
        return ids[0]
    if not ids:
        raise CLIError(f"no {kind} matches '{partial}'.")
    raise CLIError(f"ambiguous {kind} prefix '{partial}'. Use more characters.")
