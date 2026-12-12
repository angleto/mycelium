"""A person's reserved act runs only once their passkey signed for that act
(docs/adr/0112, migration 0087, task 6568cd4d).

Why a session is not enough. Every credential a person's client holds is a
string on a disk: the web app keeps its session in ``localStorage``, the
terminal in ``~/.config/mycelium/terminal``, and a model running as the same
user of the operating system reads either and sends it. The server cannot
tell that request from the person's. What a model on that machine cannot
produce is a passkey's signature with the person verified to their
authenticator: the private key does not leave it, and it signs only after
a fingerprint, a face or a PIN.

So an act reserved to a person, asked for with a session and nothing else,
does not run. The server keeps it as it received it (method, path, the
headers that decide where and as what it runs, the body) and answers with
where the person approves it. The person's passkey signs the digest of
that act, bound to a nonce, the row and the person; the request that
carries the approved row's id and has the same digest runs, once.

Two ways to the same row:

- in the web app the person clicked the act themselves: the app asks the
  authenticator at once and sends the request again;
- from the terminal, or anything else that cannot reach a passkey, the
  refusal carries a link: the person opens it on any device where they
  are signed in, reads the act and approves it, and the client that waits
  sends the request again.

What this does not do: tell the person's own click from a model's request.
Both are held, and both are approved by the person reading the act. A model
that asks for an act and sends the person the link is asking, in the open,
for that act.
"""

from __future__ import annotations

import contextvars
import datetime as dt
import hashlib
import json
import os
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session
from mycelium_core.errors import (
    ForbiddenError,
    NotFoundError,
    QuotaExceededError,
    UnprocessableError,
)
from mycelium_core.i18n import MessageCode
from mycelium_core.models.passkey import StepUp
from mycelium_core.redact import MARK, redact
from mycelium_core.services import passkeys

#: What separates an act's digest, and what a passkey signs for an act, from
#: any other digest.
_ACT = b"mycelium.act.v1\x00"
_SIGN = b"mycelium.step-up.v1\x00"


# The largest body an act is held with. The page shows the whole act, and
# what it cannot show it does not offer to sign: a larger body is refused
# rather than held, so no padding pushes what runs out of the person's
# sight. The largest body a reserved act carries is a note's, capped by
# ``note_body_max_bytes``; the envelope around it is what the 64 KiB add.
def body_shown_max() -> int:
    """Read when an act is held, not at import: a process that imports
    this module without the server's settings (a generator, a script)
    must not need them."""
    return get_settings().note_body_max_bytes + 64 * 1024


#: A field whose name ends in one of these words holds a credential: its
#: value is not kept and not shown (docs/adr/0023: no secret is returned).
#: The last word of the name, so ``tokens`` of a budget and
#: ``token_endpoint_auth_method`` stay readable and ``client_secret`` does
#: not.
_SECRET_FIELD = re.compile(
    r"(?i)(?:^|[_-])(?:secret|token|password|passwd|passphrase|api[_-]?key|"
    r"private[_-]?key|access[_-]?key|credentials?)$"
)

#: How long a row outlives its expiry, so the page can still say what
#: became of an act; the sweep deletes it then.
KEPT_AFTER_EXPIRY = dt.timedelta(days=1)

#: Acts a person may have waiting at once. A model looping on a refused act
#: would otherwise write a row per attempt.
LIVE_MAX = 20

#: The request headers that decide where an act runs and with what
#: authority, so they are part of what is signed: the same body sent to
#: another workspace, or in admin mode, is another act.
AUTHORITY_HEADERS: tuple[str, ...] = ("x-workspace-id", "x-admin-mode", "x-workspace-role")

#: The header a request carries the id of its approved step-up in.
HEADER = "x-mycelium-step-up"

Status = Literal["waiting", "approved", "used", "expired"]


@dataclass(frozen=True)
class Act:
    """A request as the server received it, reduced to what decides what
    it does."""

    method: str
    path: str
    route: str
    authority: tuple[tuple[str, str], ...]
    content_type: str
    body: bytes

    @property
    def workspace_id(self) -> uuid.UUID | None:
        raw = dict(self.authority).get("x-workspace-id")
        try:
            return uuid.UUID(raw) if raw else None
        except ValueError:
            return None

    @property
    def body_sha256(self) -> bytes:
        return hashlib.sha256(self.body).digest()

    def digest(self) -> bytes:
        return act_digest(
            self.method,
            self.path,
            self.authority,
            self.content_type,
            self.body_sha256,
        )


def act_digest(
    method: str,
    path: str,
    authority: Sequence[tuple[str, str]],
    content_type: str,
    body_sha256: bytes,
) -> bytes:
    """The digest of an act: each part length-prefixed, so no two acts
    spell the same bytes."""
    h = hashlib.sha256(_ACT)
    parts = [method.upper(), path, *(f"{k}={v}" for k, v in sorted(authority)), content_type]
    for part in parts:
        raw = part.encode()
        h.update(len(raw).to_bytes(4, "big") + raw)
    h.update(body_sha256)
    return h.digest()


def signed(nonce: bytes, step_up_id: uuid.UUID, person_id: uuid.UUID, digest: bytes) -> bytes:
    """What the passkey signs for a step-up: the act's digest bound to the
    nonce, the row and the person, computed again from the row when the
    signature comes back."""
    return hashlib.sha256(_SIGN + nonce + step_up_id.bytes + person_id.bytes + digest).digest()


# ---------------------------------------------------------------------------
# The act a request may do, for the request that carries an approval
# ---------------------------------------------------------------------------

_approved: contextvars.ContextVar[bytes | None] = contextvars.ContextVar(
    "mycelium_step_up_approved", default=None
)


def approve_this_request(digest: bytes) -> contextvars.Token[bytes | None]:
    """Record that this request's act was approved and its approval spent.
    Set by the adapter that matched the request to its row, for the length
    of the request."""
    return _approved.set(digest)


def forget(token: contextvars.Token[bytes | None]) -> None:
    _approved.reset(token)


def approved() -> bool:
    """Whether the request being served carries a spent approval of itself."""
    return _approved.get() is not None


class StepUpRequired(ForbiddenError):
    """The act is reserved to a person and the request carries no approval
    of it. The adapter that holds the request answers with where to approve
    it; a caller with no request to hold (none today) gets the refusal
    alone."""

    def __init__(self) -> None:
        super().__init__(MessageCode.STEP_UP_REQUIRED)


def require() -> None:
    """Refuse unless the request being served was approved by the person's
    passkey. Call it where an act is reserved to a person, after checking
    the caller is one."""
    if not approved():
        raise StepUpRequired()


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------


def _ttl() -> dt.datetime:
    return dt.datetime.now(dt.UTC) + dt.timedelta(seconds=get_settings().step_up_ttl_seconds)


async def hold(*, person_id: uuid.UUID, act: Act) -> StepUp:
    """Keep ``act`` for the person to approve. Refused when the person has
    :data:`LIVE_MAX` acts waiting already, or no passkey to approve one with
    (the refusal says where to register one)."""
    if not await passkeys.has_passkey(person_id):
        raise ForbiddenError(MessageCode.STEP_UP_PASSKEY_NONE)
    shown = rendered(act)
    async with admin_session() as s:
        live = (
            await s.execute(
                select(func.count())
                .select_from(StepUp)
                .where(
                    StepUp.user_id == person_id,
                    StepUp.used_at.is_(None),
                    StepUp.expires_at > func.now(),
                )
            )
        ).scalar_one()
        if live >= LIVE_MAX:
            raise QuotaExceededError(MessageCode.STEP_UP_TOO_MANY, limit=LIVE_MAX)
        row = StepUp(
            user_id=person_id,
            nonce=os.urandom(32),
            act_digest=act.digest(),
            method=act.method.upper(),
            path=act.path,
            route=act.route,
            workspace_id=act.workspace_id,
            authority=json.dumps(sorted(act.authority)),
            content_type=act.content_type,
            body=shown.encode(),
            body_size=len(act.body),
            body_sha256=act.body_sha256,
            expires_at=_ttl(),
        )
        s.add(row)
        await s.flush()
        return row


async def _row(person_id: uuid.UUID, step_up_id: uuid.UUID) -> StepUp:
    async with admin_session() as s:
        row = (
            await s.execute(
                select(StepUp).where(StepUp.id == step_up_id, StepUp.user_id == person_id)
            )
        ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(MessageCode.STEP_UP_NOT_FOUND)
    return row


def _row_digest(row: StepUp) -> bytes:
    """The digest of the act as the row keeps it, computed again rather
    than read: the page shows the row, and the passkey signs what the row
    holds."""
    authority = [(str(k), str(v)) for k, v in json.loads(row.authority)]
    return act_digest(row.method, row.path, authority, row.content_type, row.body_sha256)


def status_of(row: StepUp, now: dt.datetime | None = None) -> Status:
    now = now or dt.datetime.now(dt.UTC)
    if row.used_at is not None:
        return "used"
    if row.expires_at <= now:
        return "expired"
    return "approved" if row.approved_at is not None else "waiting"


@dataclass(frozen=True)
class Shown:
    """What the approval page shows of a held act."""

    id: uuid.UUID
    status: Status
    method: str
    path: str
    route: str
    workspace_id: uuid.UUID | None
    authority: list[tuple[str, str]]
    content_type: str
    body: str | None
    body_size: int
    body_sha256: str
    expires_at: dt.datetime
    options: dict[str, Any] | None


def _hidden(value: Any) -> Any:
    """``value`` with every credential in it taken out: a field named as
    one loses its value, and any other string loses what has the shape of
    one (``redact``)."""
    if isinstance(value, dict):
        return {
            k: (MARK if _SECRET_FIELD.search(k) and v not in (None, "") else _hidden(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_hidden(v) for v in value]
    if isinstance(value, str):
        return redact(value)
    return value


def rendered(act: Act) -> str:
    """The act's body as the page shows it, whole, with its credentials
    taken out; what is kept on the row. The raw body is never kept: the
    signature covers its digest, and the client sends it again.

    Refused, and so never held, when it cannot be shown whole: over
    :func:`body_shown_max`, or not text."""
    limit = body_shown_max()
    if len(act.body) > limit:
        raise UnprocessableError(MessageCode.STEP_UP_UNSHOWN, size=len(act.body), limit=limit)
    try:
        text = act.body.decode()
    except UnicodeDecodeError:
        raise UnprocessableError(
            MessageCode.STEP_UP_UNSHOWN, size=len(act.body), limit=limit
        ) from None
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except ValueError:
        return redact(text)
    return json.dumps(_hidden(parsed), indent=2, ensure_ascii=False, sort_keys=True)


def _body_text(row: StepUp) -> str | None:
    return row.body.decode() if row.body is not None else None


async def sweep(session: AsyncSession, *, now: dt.datetime | None = None) -> int:
    """Delete the rows :data:`KEPT_AFTER_EXPIRY` past their expiry, approved,
    spent or not. Returns how many."""
    cutoff = (now or dt.datetime.now(dt.UTC)) - KEPT_AFTER_EXPIRY
    result = await session.execute(delete(StepUp).where(StepUp.expires_at < cutoff))
    return int(getattr(result, "rowcount", 0) or 0)


async def show(*, person_id: uuid.UUID, step_up_id: uuid.UUID) -> Shown:
    """The held act as the person reads it, and, while it waits, the
    options their authenticator signs it with."""
    row = await _row(person_id, step_up_id)
    state = status_of(row)
    options = None
    if state == "waiting":
        keys = await passkeys.listing(user_id=person_id)
        if keys:
            options = passkeys.authentication_options(
                keys, signed(row.nonce, row.id, person_id, _row_digest(row))
            )
    return Shown(
        id=row.id,
        status=state,
        method=row.method,
        path=row.path,
        route=row.route,
        workspace_id=row.workspace_id,
        authority=[(str(k), str(v)) for k, v in json.loads(row.authority)],
        content_type=row.content_type,
        body=_body_text(row),
        body_size=row.body_size,
        body_sha256=row.body_sha256.hex(),
        expires_at=row.expires_at,
        options=options,
    )


async def approve(
    *, person_id: uuid.UUID, step_up_id: uuid.UUID, assertion: Mapping[str, Any]
) -> None:
    """Approve the held act with the person's passkey signature over it.

    Verified against the row as it is now, then marked approved only if it
    still waits: a second signature over the same row changes nothing."""
    row = await _row(person_id, step_up_id)
    if status_of(row) != "waiting":
        raise ForbiddenError(MessageCode.STEP_UP_SPENT)
    await passkeys.verify_assertion(
        person_id=person_id,
        expected=signed(row.nonce, row.id, person_id, _row_digest(row)),
        assertion=assertion,
    )
    async with admin_session() as s:
        done = (
            await s.execute(
                update(StepUp)
                .where(
                    StepUp.id == step_up_id,
                    StepUp.user_id == person_id,
                    StepUp.approved_at.is_(None),
                    StepUp.used_at.is_(None),
                    StepUp.expires_at > func.now(),
                )
                .values(approved_at=func.now())
                .returning(StepUp.id)
            )
        ).scalar_one_or_none()
    if done is None:
        raise ForbiddenError(MessageCode.STEP_UP_SPENT)


async def spend(*, person_id: uuid.UUID, step_up_id: uuid.UUID, act: Act) -> bool:
    """Spend the approval of ``act``, in a transaction of its own: true if
    the row is the person's, approved, unspent, unexpired and holds this
    very act. A request that fails after this does not give it back."""
    async with admin_session() as s:
        done = (
            await s.execute(
                update(StepUp)
                .where(
                    StepUp.id == step_up_id,
                    StepUp.user_id == person_id,
                    StepUp.approved_at.is_not(None),
                    StepUp.used_at.is_(None),
                    StepUp.expires_at > func.now(),
                    StepUp.act_digest == act.digest(),
                )
                .values(used_at=func.now(), body=None)
                .returning(StepUp.id)
            )
        ).scalar_one_or_none()
    return done is not None


def approve_url(step_up_id: uuid.UUID) -> str:
    """Where the person reads and approves a held act, on any device where
    they are signed in to the web app."""
    base = get_settings().frontend_base_url.rstrip("/")
    return f"{base}/step-up/{step_up_id}"
